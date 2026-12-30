// admin_app.js — the OWNER/ADMIN console: a RESPONSIVE, drill-through SPA (bottom-nav on mobile,
// left side-rail on desktop — the owner runs the club from both). Same DNA as the client + coach
// apps (one shell, hash router, capability-driven detail pages, ONE event story reused everywhere).
// Reuses AdminAPI / AdminUI / CRMUI / ClassUI / window.API — this lane is an IA re-skin, not a rebuild.
// Design spec: docs/specs/ADMIN-REDESIGN.md. Non-admins are bounced to their own app.
(function () {
  var UI, el, principal = null, view, CLUB = null, PROFILE = null;
  var DIARY_TAB = "diary";  // diary (the shared Calendar widget) | classes
  var DIARY_LISTS = null;   // cached {courts, coaches} for the calendar filters
  var money = function (m, c) { return UI.money(m || 0, c || "ZAR"); };
  function go(h) { location.hash = h; }

  // ---- boot ----------------------------------------------------------------
  async function start() {
    UI = window.UI; el = UI.el;
    await window.TFAuth.ready();
    if (!window.TFAuth.isAuthed()) { await window.TFAuth.requireAuth(); return; }
    // Fetch the club brand IN PARALLEL with whoami so first paint isn't gated on a second
    // cross-region round trip (Starter removed cold starts; the round-trips remain).
    var pendingClub = window.AdminAPI.club().catch(function () { return null; });
    var pendingProfile = window.API.getProfile().catch(function () { return null; });
    try { principal = await window.API.whoami(); }
    catch (e) { if (e.status === 401) await window.TFAuth.requireAuth(); return; }
    if (!principal) return;
    var role = principal.role;
    if (role !== "club_admin" && role !== "platform_admin") {
      location.href = role === "coach" ? "/coach" : "/portal"; return;
    }
    if (!principal.club_id) { document.body.innerHTML = '<div style="padding:40px;font-family:Inter">No club resolved.</div>'; return; }
    renderShell();
    window.addEventListener("hashchange", route);
    try { var cb = await pendingClub; if (cb) { CLUB = cb.club || {}; paintBrand(); } } catch (e) {}
    try { var pf = await pendingProfile; if (pf) { PROFILE = pf; paintBrand(); } } catch (e) {}
    route();
  }

  function clubName() { return (CLUB && CLUB.name) || "Your club"; }
  function ownerName() {
    var n = PROFILE && (PROFILE.first_name || [PROFILE.first_name, PROFILE.surname].filter(Boolean).join(" ").trim());
    return n || (principal && principal.email ? principal.email.split("@")[0] : "there");
  }
  function ownerFull() { return (PROFILE && [PROFILE.first_name, PROFILE.surname].filter(Boolean).join(" ").trim()) || ownerName(); }
  // The top-right avatar is the PERSON (owner initials); the top-left brand stays the club name.
  function initials() { var n = ownerFull().trim().split(/\s+/); return ((n[0] || "?")[0] + (n.length > 1 ? n[n.length - 1][0] : "")).toUpperCase(); }
  function paintBrand() { var a = document.getElementById("cf-avatar"); if (a) a.textContent = initials(); var b = document.getElementById("cf-brandname"); if (b) b.textContent = clubName(); }
  function greet() { var h = new Date().getHours(); return h < 12 ? "Good morning" : h < 18 ? "Good afternoon" : "Good evening"; }

  // ---- shell ---------------------------------------------------------------
  var NAV = [
    { k: "home", ic: "⌂", label: "Home" },
    { k: "people", ic: "👥", label: "People" },
    { k: "money", ic: "💰", label: "Money" },
    { k: "diary", ic: "📅", label: "Diary" },
    { k: "overview", ic: "📊", label: "Overview" },
    { k: "setup", ic: "⚙", label: "Setup" },
  ];
  function renderShell() {
    document.body.classList.add("cf-app", "cf-admin");
    if (!document.getElementById("cf-appbar")) {
      document.body.insertBefore(el("div", { class: "cf-appbar", id: "cf-appbar" }, [
        el("div", { class: "cf-brand", style: "cursor:pointer", title: "Home", onclick: function () { go("#/"); } }, [el("span", { class: "cf-logo", text: "NP" }), el("span", { id: "cf-brandname", text: clubName() })]),
        el("span", { class: "cf-spacer" }),
        el("div", { class: "cf-avatar", id: "cf-avatar", text: initials(), title: "Account", onclick: function (ev) { openAccountMenu(ev.currentTarget); } }),
      ]), document.body.firstChild);
    }
    view = document.getElementById("cf-main");
    if (!view) { view = el("main", { class: "cf-main", id: "cf-main" }); document.body.appendChild(view); }
    if (!document.getElementById("cf-bottomnav")) {
      var inner = el("div", { class: "cf-bottomnav-in" });
      NAV.forEach(function (n) { inner.appendChild(el("a", { href: "#/" + n.k, "data-nav": n.k }, [el("span", { class: "ic", text: n.ic }), el("span", { text: n.label })])); });
      document.body.appendChild(el("nav", { class: "cf-bottomnav", id: "cf-bottomnav" }, [inner]));
    }
  }
  function setActive(k) { document.querySelectorAll("#cf-bottomnav a").forEach(function (a) { a.classList.toggle("active", a.getAttribute("data-nav") === k); }); }
  function loadScript(src) { return new Promise(function (res, rej) { var s = document.createElement("script"); s.src = src; s.onload = res; s.onerror = function () { rej(new Error("Failed to load " + src)); }; document.head.appendChild(s); }); }
  async function ensureClassDeps() { if (!window.ClassUI) await loadScript("/js/class_ui.js"); }

  // ---- router --------------------------------------------------------------
  var TOP = ["home", "people", "money", "diary", "overview", "setup", "insights"];
  function route() {
    disposeCharts();   // tear down any Overview ECharts instances + resize listeners before leaving
    var parts = (location.hash || "").replace(/^#\/?/, "").split("/").filter(Boolean);
    var top = parts[0] || "home";
    setActive(TOP.indexOf(top) >= 0 ? top :
      (top === "person" ? "people" : (top === "event" || top === "game" ? "diary"
        : (top === "service" ? "setup" : ""))));
    window.scrollTo(0, 0);
    if (top === "home") return renderHome();
    if (top === "people") return renderPeople();
    if (top === "money") return renderMoney(parts[1], parts[2]);
    if (top === "diary") return renderDiary(parts[1]);
    if (top === "setup") return renderSetup(parts[1]);
    if (top === "overview" || top === "insights") return renderOverview(parts[1]);
    if (top === "person") return renderPerson(parts[1]);
    if (top === "event") return renderEvent(parts[1]);
    if (top === "game") return renderGame(parts[1]);
    if (top === "txn") return renderTxn(parts[1]);
    if (top === "roster") return renderRoster(parts[1]);
    if (top === "class") return renderClassEvent(parts[1]);
    if (top === "profile") return renderProfile();
    return renderHome();
  }

  // ---- helpers -------------------------------------------------------------
  function set(node) { view.style.opacity = 0; UI.clear(view); view.appendChild(node); requestAnimationFrame(function () { view.style.transition = "opacity .16s"; view.style.opacity = 1; }); }
  function loading() {
    var n = el("div", { class: "cf-loading", style: "min-height:200px", text: "Loading…" });
    set(n);
    setTimeout(function () { if (n.isConnected && n.textContent === "Loading…") n.textContent = "Still loading — one moment…"; }, 7000);
  }
  var card = window.UI.card, backBar = window.UI.backBar;   // shared (FRONTEND-STANDARDISATION Wave 1)

  // ---- account menu (top-right avatar) + owner personal profile -----------
  function openAccountMenu(anchor) {
    UI.menu(anchor, [
      { label: "Edit profile", onClick: function () { go("#/profile"); } },
      { label: "Switch profile", onClick: function () { window.TFAuth.signOut().then(function () { location.href = "/login"; }); } },
      "-",
      { label: "Sign out", tone: "danger", onClick: function () { window.TFAuth.signOut().then(function () { location.reload(); }); } },
    ]);
  }
  // The owner has a personal account profile (name + phone), separate from the club config in Setup.
  // Reuses the same /api/me/profile endpoint every role uses (manage_own_profile covers club_admin).
  var PROFILE_FIELDS = [["first_name", "First name", "text"], ["surname", "Surname", "text"], ["phone", "Phone", "tel"]];
  async function renderProfile() {
    loading();
    var pr = {};
    try { pr = await window.API.getProfile(); } catch (e) {}
    var wrap = el("div", {});
    wrap.appendChild(UI.pageHeader("Your profile", "Home", "#/"));
    var inputs = {};
    var c = card([el("h2", { style: "margin:0 0 10px", text: "Your details" })]);
    c.appendChild(UI.kv("Email", el("span", { class: "cf-muted", text: (pr.email || "") + "  (sign-in — can't change)" })));
    PROFILE_FIELDS.forEach(function (f) {
      var inp = el("input", { class: "cf-input", type: f[2], value: pr[f[0]] || "" });
      inputs[f[0]] = inp;
      c.appendChild(el("div", { class: "cf-field" }, [el("label", { text: f[1] }), inp]));
    });
    c.appendChild(el("div", { class: "cf-row", style: "margin-top:12px" }, [
      el("button", { class: "cf-btn cf-btn-primary cf-btn-block", text: "Save", onclick: function () {
        var body = {}; PROFILE_FIELDS.forEach(function (f) { body[f[0]] = inputs[f[0]].value.trim() || null; });
        window.API.patchProfile(body).then(function (res) { PROFILE = res || PROFILE; paintBrand(); UI.toast("Saved.", "info"); },
          function (e) { UI.toast((e && e.body && e.body.error === "VALIDATION") ? "Please check the fields." : UI.errMsg(e), "error"); });
      } }),
    ]));
    wrap.appendChild(c);
    set(wrap);
  }
  function soon(title, note) { return el("div", {}, [el("h1", { style: "margin:0 0 12px", text: title }), card([el("div", { class: "cf-empty", text: note || "Coming next in the redesign." })])]); }
  // A tappable focus card for the Home command-center.
  function focusCard(opts) {
    var head = el("div", { class: "cf-row", style: "justify-content:space-between;align-items:center;margin-bottom:8px" }, [
      el("h2", { style: "margin:0;font-size:1.05rem", text: opts.title }),
      opts.to ? el("button", { class: "cf-btn cf-btn-sm cf-btn-ghost", text: opts.cta || "Open ›", onclick: function () { go(opts.to); } }) : null,
    ].filter(Boolean));
    var c = card([head]);
    (opts.body || []).forEach(function (n) { if (n) c.appendChild(n); });
    return c;
  }
  function statLine(pairs) {
    return el("div", { class: "cf-row", style: "gap:18px;flex-wrap:wrap" }, pairs.map(function (p) {
      return el("div", {}, [el("div", { style: "font-size:1.25rem;font-weight:800;color:" + (p.tone === "bad" ? "var(--danger,#c0392b)" : "inherit"), text: p.value }),
        el("div", { class: "cf-muted", style: "font-size:.8rem", text: p.label })]);
    }));
  }

  // ---- HOME (the command center — money · today · people · approvals) ------
  async function renderHome() {
    loading();
    var hub = {}, today = { events: [] }, earn = null;
    var tk = UI.dateKey(new Date());
    try { hub = await window.AdminAPI.home(); } catch (e) {}
    try { today = await window.API.master({ date_from: tk + "T00:00:00", date_to: tk + "T23:59:59" }); } catch (e) {}
    try { earn = await window.AdminAPI.earningsByService(); } catch (e) {}
    var mo = hub.money || {}, pe = hub.people || {}, ap = hub.approvals || {}, cur = mo.currency || "ZAR";
    var wrap = el("div", {});
    wrap.appendChild(el("div", { class: "cf-greet" }, [
      el("div", {}, [el("h1", { text: greet() + ", " + ownerName() }), el("p", { text: clubName() + " — here's what needs you." }),
        el("div", { class: "cf-row", style: "gap:8px;margin-top:10px;flex-wrap:wrap" }, [
          el("button", { class: "cf-btn cf-btn-sm", text: "Edit profile", onclick: function () { go("#/profile"); } }),
        ])]),
    ]));

    // 1) Today at the club. A lesson is a coach row + an auto-held court row — collapse to ONE (drop the
    // held court) so the counts + list never double-count a lesson as a lesson AND a court.
    var live = (today.events || []).filter(function (e) { return e.status !== "cancelled" && !e.held_for_lesson; })
      .sort(function (a, b) { return String(a.starts_at).localeCompare(String(b.starts_at)); });
    var byType = { court: 0, lesson: 0, class: 0 };
    live.forEach(function (e) { var t = (e.booking_type || "court").toLowerCase(); if (byType[t] != null) byType[t]++; });
    var todayBody = [statLine([
      { value: live.length, label: "Booked today" },
      { value: byType.lesson, label: "Lessons" },
      { value: byType.class, label: "Classes" },
      { value: byType.court, label: "Courts" },
    ])];
    if (live.length) {
      var tl = el("div", { class: "cf-list", style: "margin-top:10px" });
      live.slice(0, 4).forEach(function (ev) {
        var t = (ev.booking_type || "court").toLowerCase();
        var row = el("div", { class: "cf-item" + (ev.id ? " cf-item-tap" : "") }, [
          el("span", { class: "cf-chip " + (["court", "lesson", "class"].indexOf(t) >= 0 ? t : "court"), text: t }),
          el("div", { class: "cf-item-main" }, [el("div", { class: "cf-item-t", text: UI.fmtTime(ev.starts_at) + "  " + (ev.resource_name || "Booking") }),
            el("div", { class: "cf-item-s", text: (ev.booked_by_name || "") })]),
        ]);
        if (ev.id) row.addEventListener("click", function () { go("#/event/" + ev.id); });
        tl.appendChild(row);
      });
      todayBody.push(tl);
    } else { todayBody.push(el("div", { class: "cf-empty", text: "Nothing booked today yet." })); }
    wrap.appendChild(focusCard({ title: "Today at the club", to: "#/diary", cta: "Open diary ›", body: todayBody }));

    // 2) Money — the SAME reconciling triad band the Money tab leads with (this month at a glance).
    // Falls back to the lighter home() stat line if the earnings read failed.
    var moneyBody = (earn && earn.summary)
      ? [clubMoneyBand(earn)]
      : [statLine([
          { value: money(mo.owed_to_club_minor, cur), label: "Owed to the club", tone: (mo.owed_to_club_minor > 0 ? "bad" : "") },
          { value: money(mo.net_revenue_minor, cur), label: "Net revenue (mo)" },
          { value: money(mo.rent_due_minor, cur), label: "Coach settlements due" },
          { value: (mo.active_members || 0), label: "Active members" },
        ])];
    wrap.appendChild(focusCard({ title: "Money", to: "#/money", cta: "Settle & review ›", body: moneyBody }));

    // 3) People needing attention
    var pBody = [statLine([
      { value: pe.new_signups_7d || 0, label: "New signups (7d)" },
      { value: pe.coach_invites_pending || 0, label: "Coach invites pending" },
      { value: pe.memberships_expiring_14d || 0, label: "Renewals due (14d)" },
      { value: pe.trials_ending_7d || 0, label: "Trials ending (7d)" },
    ])];
    wrap.appendChild(focusCard({ title: "People needing attention", to: "#/people", cta: "View people ›", body: pBody }));

    // 4) Approvals / decisions
    // "Nothing waiting" must mean NOTHING IS WAITING — never "the read failed". A silent zero here
    // is a false all-clear on somebody's money, and it looks identical to the real thing.
    var nRef = ap.refund_requests_pending || 0;
    var refErr = ap.refund_requests_error === true;
    wrap.appendChild(focusCard({ title: "To approve / decide", to: "#/money/approvals", cta: "Go to requests ›", body: [
      refErr ? el("div", { class: "cf-empty", text: "Couldn't check refund requests — open Money → Refund requests." })
      : nRef ? el("div", { class: "cf-item cf-item-tap", onclick: function () { go("#/money/approvals"); } }, [
        el("span", { class: "cf-chip held", text: nRef }),
        el("div", { class: "cf-item-main" }, [el("div", { class: "cf-item-t", text: "Refund request" + (nRef === 1 ? "" : "s") + " awaiting you" }), el("div", { class: "cf-item-s", text: "Tap to open the transaction and decide" })]),
        el("span", { class: "cf-muted", text: "›" }),
      ]) : el("div", { class: "cf-empty", text: "Nothing waiting for a decision. 🎉" }),
    ] }));

    // Reports shortcut → the Overview tab
    wrap.appendChild(card([el("div", { class: "cf-item cf-item-tap", onclick: function () { go("#/overview"); } }, [
      el("span", { class: "cf-chip", text: "📊" }),
      el("div", { class: "cf-item-main" }, [el("div", { class: "cf-item-t", text: "Business overview" }), el("div", { class: "cf-item-s", text: "Traffic, bookings, revenue, members, NPS — daily" })]),
      el("span", { class: "cf-muted", text: "›" }),
    ])]));
    set(wrap);
  }

  // ---- PEOPLE (roster + slicer + search → the unified person 360) -----------
  var PEOPLE = { rows: [], slice: "all", q: "", sort: "name" };
  // Roster row helpers: a single STATUS label (no "Membership Member" dupe) + compact recency.
  function pStatus(r) {
    if (r.role === "coach") return "Coach";
    if (r.role === "guest") return "Guest";
    if (r.role === "club_admin" || r.role === "platform_admin") return "Admin";
    if (r.has_paid_membership) return "Membership";
    if (r.on_trial) return "Trial";
    return "PAYG";
  }
  function shortDate(iso) { try { var d = new Date(iso); return d.getDate() + " " + d.toLocaleDateString("en-ZA", { month: "short" }); } catch (e) { return ""; } }
  function daysSince(iso) { try { return (Date.now() - new Date(iso).getTime()) / 86400000; } catch (e) { return Infinity; } }
  function atRisk(r) { return !!r.last_seen && daysSince(r.last_seen) > 60; }               // was active, now lapsing
  function recentJoin(r) { return !!r.first_seen && daysSince(r.first_seen) <= 30; }        // first session ≤ 30d
  // People segmentation — TWO groups (each a single-select filter; drill a row to the 360):
  //   STATUS  (mutually exclusive over members): Members = PAYG + Memberships + Trial. Plus the
  //           role views (Coaches/Guests/Admins) and All.
  //   HOLDINGS (overlapping): who holds an active prepaid pack, split by service kind.
  var STATUS_SLICES = [
    ["all", "All"], ["owes", "Owes money"], ["at_risk", "At risk"], ["recent", "New (30d)"],
    ["members", "Members"], ["payg", "PAYG"], ["membership", "Memberships"],
    ["trial", "Trial"], ["coaches", "Coaches"], ["guests", "Guests"], ["admins", "Admins"],
  ];
  // Services the client uses — the 3 booking types (court/lesson/class), by real activity (overlapping).
  var SERVICE_SLICES = [
    ["does_lesson", "Lessons"], ["does_class", "Classes"], ["does_court", "Courts"],
  ];
  // "By coach" — one chip per coach a client is linked to (lesson bookings + class enrolments +
  // packs; packs are coach-scoped + the coach is paid). Built dynamically from the roster.
  function coachName(id) { return (PEOPLE.coachName && PEOPLE.coachName[id]) || "Coach"; }
  function coachSlices() {
    var ids = {}, out = [];
    PEOPLE.rows.forEach(function (r) { (r.coach_ids || []).forEach(function (id) { ids[id] = 1; }); });
    Object.keys(ids).forEach(function (id) { out.push(["coach:" + id, coachName(id)]); });
    return out.sort(function (a, b) { return a[1].localeCompare(b[1]); });
  }
  // Service-type DRILL: under a selected category (court/lesson/class), the specific named services.
  var CAT_KIND = { does_court: "court_booking", does_lesson: "lesson", does_class: "class" };
  var CAT_TITLE = { court_booking: "▸ Court services", lesson: "▸ Lesson services", class: "▸ Class types" };
  function activeCategoryKind() {
    var s = PEOPLE.slice || "";
    if (CAT_KIND[s]) return CAT_KIND[s];
    if (s.indexOf("svc:") === 0) { var p = PEOPLE.products && PEOPLE.products[s.slice(4)]; return p ? p.kind : null; }
    return null;
  }
  function svcSlices(kind) {
    if (!kind) return [];
    var names = {}, out = [];
    PEOPLE.rows.forEach(function (r) {
      (r.service_ids || []).forEach(function (id) {
        var p = PEOPLE.products && PEOPLE.products[id];
        if (p && p.kind === kind) names[id] = p.name || "Service";
      });
    });
    Object.keys(names).forEach(function (id) { out.push(["svc:" + id, names[id]]); });
    return out.sort(function (a, b) { return a[1].localeCompare(b[1]); });
  }
  function pName(r) { return r.display_name || [r.first_name, r.surname].filter(Boolean).join(" ").trim() || r.email || "Member"; }
  function pInit(r) { var n = pName(r).split(/\s+/); return ((n[0] || "?")[0] + (n.length > 1 ? n[n.length - 1][0] : "")).toUpperCase(); }
  function pSlice(r) {
    if (r.role === "coach") return "coaches";
    if (r.role === "guest") return "guests";
    if (r.role === "club_admin" || r.role === "platform_admin") return "admins";
    return "members";
  }
  function pRoleLabel(r) { return { coach: "Coach", guest: "Guest", club_admin: "Admin", platform_admin: "Admin", member: "Member" }[r.role] || r.role; }
  function isMember(r) { return pSlice(r) === "members"; }
  // Does a person match the active slice? Billing statuses are member-scoped + mutually exclusive
  // (a member is exactly one of PAYG / Membership / Trial, so those three sum to Members).
  function matchSlice(r, slice) {
    if (slice.indexOf("coach:") === 0) return (r.coach_ids || []).indexOf(slice.slice(6)) >= 0;
    if (slice.indexOf("svc:") === 0) return (r.service_ids || []).indexOf(slice.slice(4)) >= 0;
    switch (slice) {
      case "all": return true;
      case "owes": return (r.owed_minor || 0) > 0;                                           // open balance
      case "at_risk": return isMember(r) && atRisk(r);                                        // lapsing (no visit 60d)
      case "recent": return isMember(r) && recentJoin(r);                                     // joined ≤ 30d
      case "members": return isMember(r);
      case "coaches": case "guests": case "admins": return pSlice(r) === slice;
      case "membership": return isMember(r) && !!r.has_paid_membership;                       // active PAID plan
      case "trial": return isMember(r) && !!r.on_trial && !r.has_paid_membership;              // 7 Day Trial Period
      case "payg": return isMember(r) && !r.has_paid_membership && !r.on_trial;                // no coverage
      case "does_lesson": return !!r.does_lesson;
      case "does_class": return !!r.does_class;
      case "does_court": return !!r.does_court;
      default: return false;
    }
  }
  function allSlices() { return STATUS_SLICES.concat(HOLDINGS_SLICES); }
  function peopleFiltered() {
    var q = (PEOPLE.q || "").trim().toLowerCase(), seen = {}, out = [];
    PEOPLE.rows.forEach(function (r) {
      if (!matchSlice(r, PEOPLE.slice)) return;
      if (q && (pName(r) + " " + (r.email || "")).toLowerCase().indexOf(q) < 0) return;
      if (seen[r.user_id]) return; seen[r.user_id] = 1;   // one row per person across role dupes
      out.push(r);
    });
    if (PEOPLE.sort === "owed") out.sort(function (a, b) { return (b.owed_minor || 0) - (a.owed_minor || 0); });
    else if (PEOPLE.sort === "recent") out.sort(function (a, b) { return new Date(b.last_seen || 0) - new Date(a.last_seen || 0); });
    // else "name" — the backend already returns surname/first-name order.
    return out;
  }
  function sliceCount(k) {
    var s = {};
    PEOPLE.rows.forEach(function (r) { if (matchSlice(r, k)) s[r.user_id] = 1; });
    return Object.keys(s).length;
  }
  async function renderPeople() {
    loading();
    try { PEOPLE.rows = (await window.AdminAPI.people()).people || []; }
    catch (e) { set(el("div", {}, [el("h1", { text: "People" }), el("div", { class: "cf-empty", text: UI.errMsg(e) })])); return; }
    // Coach names for the "By coach" holdings filter (best-effort; the filter degrades to "Coach").
    try {
      PEOPLE.coachName = {};
      ((await window.AdminAPI.coaches()).coaches || []).forEach(function (c) {
        PEOPLE.coachName[c.user_id || c.id] = c.display_name || [c.first_name, c.surname].filter(Boolean).join(" ").trim() || c.email || "Coach";
      });
    } catch (e) { PEOPLE.coachName = PEOPLE.coachName || {}; }
    // Product catalogue (id → name+kind) for the service-type drill under a category.
    try {
      PEOPLE.products = {};
      ((await window.AdminAPI.products()).products || []).forEach(function (p) {
        PEOPLE.products[p.id] = { name: p.name, kind: p.kind };
      });
    } catch (e) { PEOPLE.products = PEOPLE.products || {}; }
    paintPeople();
  }
  function paintPeople() {
    var wrap = el("div", {});
    wrap.appendChild(el("div", { class: "cf-row", style: "justify-content:space-between;align-items:center;margin:0 0 10px" }, [
      el("h1", { style: "margin:0", text: "People" }),
      el("button", { class: "cf-btn cf-btn-sm cf-btn-primary", text: "+ New client", onclick: function () { newClient(); } }),
    ]));
    // Search (list-only re-render so focus is kept while typing).
    var listBox = el("div", {});
    wrap.appendChild(el("input", {
      class: "cf-input", type: "search", placeholder: "Search name or email…", value: PEOPLE.q,
      style: "margin-bottom:10px",
      oninput: function (e) { PEOPLE.q = e.target.value; paintPeopleList(listBox); },
    }));
    // Slicer — two rows: billing STATUS (Members = PAYG + Memberships + Trial, plus role views)
    // then HOLDINGS (who holds an active pack, by service). An empty slice is hidden (keep All +
    // the active one) so the bars stay clean. Single-select across both rows.
    function segRow(slices, label) {
      var chips = [];
      slices.forEach(function (sl) {
        var n = sliceCount(sl[0]);
        if (n === 0 && sl[0] !== "all" && sl[0] !== PEOPLE.slice) return;
        chips.push(el("button", {
          class: PEOPLE.slice === sl[0] ? "on" : "", text: sl[1] + " · " + n,
          onclick: function () { PEOPLE.slice = sl[0]; paintPeople(); },
        }));
      });
      if (!chips.length) return null;
      var seg = el("div", { class: "cf-segment cf-seg-lg", style: "margin-bottom:8px" });
      chips.forEach(function (c) { seg.appendChild(c); });
      return el("div", {}, [
        el("div", { class: "cf-muted", style: "font-size:.68rem;font-weight:700;text-transform:uppercase;letter-spacing:.05em;margin:2px 0 4px", text: label }),
        seg,
      ]);
    }
    var statusRow = segRow(STATUS_SLICES, "Status");
    var servicesRow = segRow(SERVICE_SLICES, "Services used");
    var catKind = activeCategoryKind();
    var svcRow = catKind ? segRow(svcSlices(catKind), CAT_TITLE[catKind] || "▸ Services") : null;
    var coachRow = segRow(coachSlices(), "By coach");
    if (statusRow) wrap.appendChild(statusRow);
    if (servicesRow) wrap.appendChild(servicesRow);
    if (svcRow) wrap.appendChild(svcRow);   // service-type drill (shows when a category is active)
    if (coachRow) wrap.appendChild(coachRow);
    // Sort toggle — Name (default) · Owed (chase-up) · Recent (last active first).
    var sortSeg = el("div", { class: "cf-row", style: "gap:6px;align-items:center;margin:4px 0 10px" }, [
      el("span", { class: "cf-muted", style: "font-size:.68rem;font-weight:700;text-transform:uppercase;letter-spacing:.05em", text: "Sort" }),
    ]);
    [["name", "Name"], ["owed", "Owed"], ["recent", "Recent"]].forEach(function (s) {
      sortSeg.appendChild(el("button", { class: "cf-btn cf-btn-sm" + (PEOPLE.sort === s[0] ? " cf-btn-primary" : " cf-btn-ghost"), text: s[1], onclick: function () { PEOPLE.sort = s[0]; paintPeople(); } }));
    });
    wrap.appendChild(sortSeg);
    wrap.appendChild(listBox);
    paintPeopleList(listBox);
    set(wrap);
  }
  function paintPeopleList(box) {
    UI.clear(box);
    var rows = peopleFiltered();
    if (!rows.length) { box.appendChild(el("div", { class: "cf-empty", text: "No one here yet." })); return; }
    var c = card([]), l = el("div", { class: "cf-list" });
    rows.forEach(function (r) {
      // Row = name · status (one label, no "Membership Member" dupe), recency underneath, and the money
      // that matters at a glance: a red "R450 owed" chip when they have an open balance. No-name Wix
      // imports show the email ONCE as the title (not repeated below).
      var owed = r.owed_minor || 0;
      var seen = r.last_seen ? ("Last seen " + shortDate(r.last_seen) + (r.last_kind ? " · " + r.last_kind : "")) : "No visits yet";
      l.appendChild(el("div", { class: "cf-item cf-item-tap", onclick: function () { go("#/person/" + r.user_id); } }, [
        el("div", { class: "cf-avatar", style: "width:34px;height:34px;font-size:.8rem", text: pInit(r) }),
        el("div", { class: "cf-item-main" }, [
          el("div", { class: "cf-item-t" }, [
            el("span", { text: pName(r) }),
            el("span", { class: "cf-muted", style: "font-weight:400;font-size:.85rem", text: " · " + pStatus(r) }),
          ]),
          el("div", { class: "cf-item-s", text: seen }),
        ]),
        (owed > 0 ? el("span", { class: "cf-chip cf-chip-bad", text: money(owed, clubCur()) + " owed" }) : null),
        el("span", { class: "cf-muted", text: "›" }),
      ].filter(Boolean)));
    });
    c.appendChild(l); box.appendChild(c);
  }

  // ---- PERSON 360 (the unified client record — ONE widget, config only) ------
  // Widgets.ClientRecord is the SINGLE render layer for a client record across admin/coach/client
  // (golden rule). Admin scope wires the full staff action set; the data comes from the one
  // client360 composer (AdminAPI.person → GET /api/admin/people/:id, scope='admin').
  function renderPerson(id) {
    var host = el("div", {});
    set(host);
    var invActs = invoiceActions(function () { renderPerson(id); });
    window.Widgets.ClientRecord.mount(host, {
      scope: { id: id, role: "admin" },
      back: { label: "People", hash: "#/people" },
      // The raw transaction-log "Activity" ream is RETIRED — bookings-as-events (each drilling to the
      // fold + Transactions) are the record now. (showActivity defaults off.)
      fields: {},
      data: { get: function (i, m) { return window.AdminAPI.person(i, m).then(function (r) { return r.person; }); } },
      onNavigate: function (t) {
        if (!t || !t.id) return;
        if (t.kind === "person") go("#/person/" + t.id);
        else if (t.kind === "class") go("#/class/" + t.id);
        else if (t.kind === "order") go("#/txn/" + t.id);   // a purchase (pack/membership/invoice) record
        else go("#/event/" + t.id);
      },
      actions: {
        // Edit the client's contact/details (the widget opens its editor; PATCH /api/admin/clients/:id).
        edit: { run: function (body) { return window.AdminAPI.updateClient(id, body); } },
        // Membership + packages
        issue: { manual: true, run: function (pn) { issuePackage(id, pn.name); } },
        revoke_membership: {
          confirm: function (pn) { return "Cancel " + (pn.name || "this member") + "'s membership? Their courts revert to pay-as-you-go."; },
          done: "Membership cancelled.", run: function () { return window.AdminAPI.revokeMembership(id); },
        },
        wallet_adjust: { manual: true, run: function (w) { walletAdjustModal(id, w, function () { renderPerson(id); }); } },
        wallet_expire: {
          tone: "danger",
          confirm: function (w) { return "Remove '" + (w.label || "this pack") + "'? Its balance is zeroed and it can no longer be used (kept for audit)."; },
          done: "Package removed.", run: function (w) { return window.AdminAPI.walletExpire(id, w.wallet_id, { reason: "admin removed" }); },
        },
        // Owed statement lines
        discount: { manual: true, run: function (it) { discountOrderModal(it, function () { renderPerson(id); }); } },
        void: {
          confirm: function (it) { return "Void " + money(it.amount_minor, it.currency || clubCur()) + " (" + (it.description || it.category || "this charge") + ")? Clears it off their statement."; },
          done: "Voided.", run: function (it) { return window.AdminAPI.voidOrder(it.order_id, { write_off: false }); },
        },
        write_off: {
          tone: "danger",
          confirm: function (it) { return "Write off " + money(it.amount_minor, it.currency || clubCur()) + "? Forgives the debt — no money is collected."; },
          done: "Written off.", run: function (it) { return window.AdminAPI.voidOrder(it.order_id, { write_off: true }); },
        },
        // The SAME action the transaction record uses — one definition, four call sites.
        unreceipt: unreceiptAction(function (it) { return it.order_id || it.id; }),
        // Declared so the record's has() gate passes; the widget opens the member's app itself.
        view_as: { manual: true, run: function () {} },
        // Online payment refund (reuses the shared refund modal)
        refund: { manual: true, run: function (pay) { refundModal(pay.order_id, { amount_minor: pay.amount_minor, currency: pay.currency_code || clubCur() }, function () { renderPerson(id); }); } },
        // Invoices — issue one for the current outstanding balance, mark an unpaid one paid (EFT/cash),
        // or void it. All render over the LIVE orders, so paid-status always matches the statement.
        issue_statement_invoice: { manual: true, run: function () { issueStatementInvoice(id); } },
        // ONE definition, shared with Money → Invoices (invoiceActions below).
        invoice_mark_paid: invActs.invoice_mark_paid,
        invoice_void: invActs.invoice_void,
        invoice_void_keep_charges: invActs.invoice_void_keep_charges,
        // Decide a pending refund REQUEST in place (same endpoints as Money → Approvals; the record
        // reloads on success so the status updates here without leaving the client). A cancelled prompt
        // returns a rejected promise → the widget silently aborts (runAct only toasts a truthy error).
        // THE refund modal here too (amount + note + cancel), so approving from the client record can
        // part-refund exactly as it can from the transaction record — one dialog, one behaviour.
        approve_refund_request: {
          manual: true,
          run: function (r) { decideRefund(r, "approve", function () { renderPerson(id); }); },
        },
        decline_refund_request: {
          tone: "ghost", done: "Declined.",
          run: function (r) {
            var note = window.prompt("Decline this request? Reason (shown to the member):", "");
            if (note === null) return Promise.reject();
            return window.AdminAPI.declineRefundRequest(r.id, { note: note });
          },
        },
      },
    });
  }

  // New client-record edit modals (admin only) — general order discount + pack-balance adjust.
  function discountOrderModal(it, onDone) {
    var cur = it.currency || clubCur();
    var m = UI.modal("Apply a discount", {});
    var curAmt = it.amount_minor || 0;
    m.body.appendChild(el("p", { class: "cf-muted", style: "margin:0 0 10px;font-size:.85rem",
      text: (it.description || it.category || "Charge") + " — currently " + money(curAmt, cur) + ". Set the new amount; the original is kept for the record." }));
    var amt = el("input", { class: "cf-input", type: "number", step: "0.01", min: "0", placeholder: "New amount, e.g. 250.00" });
    var reason = el("input", { class: "cf-input", placeholder: "Reason (shown on the statement)" });
    m.body.appendChild(el("div", { class: "cf-field" }, [el("label", { text: "New amount" }), amt]));
    m.body.appendChild(el("div", { class: "cf-field" }, [el("label", { text: "Reason" }), reason]));
    var btn = el("button", { class: "cf-btn cf-btn-primary", text: "Apply discount" });
    m.body.appendChild(el("div", { class: "cf-row", style: "justify-content:flex-end;gap:8px;margin-top:12px" }, [
      el("button", { class: "cf-btn", text: "Cancel", onclick: m.close }), btn,
    ]));
    btn.addEventListener("click", async function () {
      var f = parseFloat(amt.value);
      if (isNaN(f) || f < 0) { UI.toast("Enter a valid amount.", "warn"); return; }
      var newMinor = Math.round(f * 100);
      if (newMinor >= curAmt) { UI.toast("The new amount must be lower than " + money(curAmt, cur) + ".", "warn"); return; }
      var why = reason.value.trim();
      if (!why) { UI.toast("A reason is required.", "warn"); return; }
      btn.disabled = true;
      try { await window.AdminAPI.discountOrder(it.order_id, { new_amount_minor: newMinor, reason: why }); UI.toast("Discount applied.", "info"); m.close(); if (onDone) onDone(); }
      catch (e) { btn.disabled = false; UI.toast(UI.errMsg(e), "error"); }
    });
  }
  function walletAdjustModal(clientId, w, onDone) {
    var m = UI.modal("Adjust package balance", {});
    var sess = (w.sessions_remaining != null ? w.sessions_remaining : Math.round((w.minutes_remaining || 0) / (w.base_minutes || 60)));
    m.body.appendChild(el("p", { class: "cf-muted", style: "margin:0 0 10px;font-size:.85rem",
      text: (w.label || "Package") + " — currently " + sess + " session" + (sess === 1 ? "" : "s") + " left. Add (+) or subtract (−) sessions; the change is logged." }));
    var delta = el("input", { class: "cf-input", type: "number", step: "1", placeholder: "e.g. 2 to add, -1 to remove" });
    var reason = el("input", { class: "cf-input", placeholder: "Reason (e.g. goodwill, correction)" });
    m.body.appendChild(el("div", { class: "cf-field" }, [el("label", { text: "Sessions to add / remove" }), delta]));
    m.body.appendChild(el("div", { class: "cf-field" }, [el("label", { text: "Reason" }), reason]));
    var btn = el("button", { class: "cf-btn cf-btn-primary", text: "Apply" });
    m.body.appendChild(el("div", { class: "cf-row", style: "justify-content:flex-end;gap:8px;margin-top:12px" }, [
      el("button", { class: "cf-btn", text: "Cancel", onclick: m.close }), btn,
    ]));
    btn.addEventListener("click", async function () {
      var d = parseInt(delta.value, 10);
      if (isNaN(d) || d === 0) { UI.toast("Enter a non-zero number of sessions.", "warn"); return; }
      btn.disabled = true;
      try { await window.AdminAPI.walletAdjust(clientId, w.wallet_id, { delta_sessions: d, reason: reason.value.trim() || null }); UI.toast("Package updated.", "info"); m.close(); if (onDone) onDone(); }
      catch (e) { btn.disabled = false; UI.toast(UI.errMsg(e), "error"); }
    });
  }
  // ---- person money/membership actions -------------------------------------
  async function issuePackage(id, name) {
    var m = UI.modal("Issue a package" + (name ? " · " + name : ""), { lg: true });
    var mplans = [], bplans = [];
    try { mplans = (await window.AdminAPI.membershipPlans()).plans || []; } catch (e) {}
    try { bplans = (await window.AdminAPI.bundlePlans()).plans || []; } catch (e) {}
    mplans = mplans.filter(function (p) { return p.active !== false; });
    bplans = bplans.filter(function (p) { return p.active !== false; });

    var kind = "membership";
    var kmem = el("button", { class: "cf-btn cf-btn-sm cf-btn-primary", text: "Membership" });
    var kpack = el("button", { class: "cf-btn cf-btn-sm", text: "Session pack" });

    // Membership: package (tier) → term, TWO steps. Pack: single select.
    var memGroups = [], byTier = {};
    mplans.forEach(function (p) {
      var key = p.tier || "Membership";
      if (!byTier[key]) { byTier[key] = { name: key, rows: [] }; memGroups.push(byTier[key]); }
      byTier[key].rows.push(p);
    });
    var memPkg = el("select", { class: "cf-input" });
    var memTerm = el("select", { class: "cf-input" });
    var start = el("input", { class: "cf-input", type: "date", value: UI.dateKey(new Date()) });
    var memBox = el("div", {}, [
      el("div", { class: "cf-grid cf-grid-2" }, [
        el("div", { class: "cf-field" }, [el("label", { text: "Package" }), memPkg]),
        el("div", { class: "cf-field" }, [el("label", { text: "Term" }), memTerm]),
      ]),
      el("div", { class: "cf-field" }, [el("label", { text: "Start date (when cover begins)" }), start]),
    ]);
    var packSel = el("select", { class: "cf-input" });
    var packBox = el("div", {}, [el("div", { class: "cf-field" }, [el("label", { text: "Pack" }), packSel])]);
    var amountLine = el("div", { style: "margin:8px 0 10px;font-weight:800" });

    function termLabel(p) { return p.term_months ? (p.term_months + (p.term_months === 1 ? " month" : " months")) : (p.label || "term"); }
    function selectedPlan() {
      if (kind === "membership") { var g = memGroups[memPkg.selectedIndex]; return g ? g.rows[memTerm.selectedIndex] : null; }
      return bplans[packSel.selectedIndex] || null;
    }
    function syncAmount() { var p = selectedPlan(); amountLine.textContent = p ? ("Amount: " + money(p.amount_minor, p.currency)) : "—"; }
    function fillTerms() {
      UI.clear(memTerm);
      var g = memGroups[memPkg.selectedIndex];
      if (g) g.rows.forEach(function (p) { memTerm.appendChild(el("option", { text: termLabel(p) + " · " + money(p.amount_minor, p.currency) })); });
      syncAmount();
    }
    memPkg.addEventListener("change", fillTerms);
    memTerm.addEventListener("change", syncAmount);
    packSel.addEventListener("change", syncAmount);
    if (memGroups.length) { memGroups.forEach(function (g) { memPkg.appendChild(el("option", { text: g.name })); }); fillTerms(); }
    else { memPkg.appendChild(el("option", { value: "", text: "None configured — add in Setup" })); }
    if (bplans.length) { bplans.forEach(function (p) { packSel.appendChild(el("option", { text: p.label + (p.sessions_count ? " · " + p.sessions_count + " sessions" : "") + " · " + money(p.amount_minor, p.currency) })); }); }
    else { packSel.appendChild(el("option", { value: "", text: "None configured — add in Setup" })); }

    function setKind(k) {
      kind = k;
      kmem.className = "cf-btn cf-btn-sm" + (k === "membership" ? " cf-btn-primary" : "");
      kpack.className = "cf-btn cf-btn-sm" + (k === "pack" ? " cf-btn-primary" : "");
      memBox.style.display = k === "membership" ? "" : "none";
      packBox.style.display = k === "pack" ? "" : "none";
      syncAmount();
    }
    kmem.addEventListener("click", function () { setKind("membership"); });
    kpack.addEventListener("click", function () { setKind("pack"); });

    // Payment: owe (PAYG) or mark paid now (offline).
    var payOwe = el("input", { type: "radio", name: "pkgpay", checked: true });
    var payPaid = el("input", { type: "radio", name: "pkgpay" });
    var provSel = el("select", { class: "cf-input", style: "max-width:190px;display:none;margin-top:6px" }, [
      el("option", { value: "cash", text: "Cash" }),
      el("option", { value: "eft", text: "EFT / transfer" }),
      el("option", { value: "card_at_desk", text: "Card at desk" }),
    ]);
    function syncPay() { provSel.style.display = payPaid.checked ? "" : "none"; }
    payOwe.addEventListener("change", syncPay); payPaid.addEventListener("change", syncPay);

    m.body.appendChild(el("p", { class: "cf-muted", style: "margin:0 0 8px;font-size:.85rem",
      text: "Issue a membership or a prepaid session pack. It activates immediately; choose whether it's already paid or owed (they can then pay online, or you mark it paid)." }));
    m.body.appendChild(el("div", { class: "cf-row", style: "gap:8px;margin-bottom:12px" }, [kmem, kpack]));
    m.body.appendChild(memBox);
    m.body.appendChild(packBox);
    m.body.appendChild(amountLine);
    m.body.appendChild(el("div", { class: "cf-field" }, [el("label", { text: "Payment" }),
      el("div", {}, [
        el("label", { class: "cf-row", style: "gap:8px;margin-bottom:6px" }, [payOwe, el("span", { text: "Owe — collect later (PAYG)" })]),
        el("label", { class: "cf-row", style: "gap:8px;align-items:center" }, [payPaid, el("span", { text: "Mark as paid now (offline)" }), provSel]),
      ])]));
    var btn = el("button", { class: "cf-btn cf-btn-primary", text: "Issue package" });
    m.body.appendChild(el("div", { class: "cf-row", style: "justify-content:flex-end;gap:8px;margin-top:12px" }, [
      el("button", { class: "cf-btn", text: "Cancel", onclick: m.close }), btn,
    ]));
    setKind("membership");

    btn.addEventListener("click", async function () {
      var p = selectedPlan();
      if (!p) { UI.toast("No package to issue — add one in Setup first.", "warn"); return; }
      var body = { kind: kind, mark_paid: payPaid.checked };
      if (kind === "membership") { body.price_id = p.price_id; if (start.value) body.start_date = start.value; }
      else { body.bundle_plan_id = p.id; }
      if (payPaid.checked) body.pay_provider = provSel.value;
      btn.disabled = true;
      try { await window.AdminAPI.issuePackage(id, body); UI.toast(payPaid.checked ? "Issued + marked paid." : "Issued — owed on their statement.", "info"); m.close(); renderPerson(id); }
      catch (e) { btn.disabled = false; UI.toast(UI.errMsg(e), "error"); }
    });
  }
  // The ONE shared new-client modal (CRMUI.createClientModal — same component the coach uses).
  function newClient() {
    window.CRMUI.createClientModal({
      onCreate: function (body) { return window.AdminAPI.createClient(body); },
      onDone: function (res) { if (res && res.user_id) go("#/person/" + res.user_id); },   // → their record (issue membership)
    });
  }
  // (revokeMembership / voidOrder wrappers removed — the client record now drives these directly
  //  through Widgets.ClientRecord actions calling AdminAPI.revokeMembership / AdminAPI.voidOrder.)
  // ---- MONEY (Setup-style: a clean section menu → focused pages) ----------------------------
  var MONEY_MONTH = null; // 'YYYY-MM' for Sales by day (null = current month)
  // The Money tab is a MENU: the reconciling band + these sections. "Revenue per service" is the nested
  // drill (service → coach/club → client → transaction → the shared record). (Coach settlement + Online
  // payments were retired — settlement lives in the coach's own balance; "online payments" duplicated
  // Sales by day, which now nets reversals.)
  var MONEY_SECTIONS = [
    ["invoice", "New invoice", "Bill a client for a service (× times) or a custom fee — emailed to pay online"],
    ["invoices", "Invoices & receipting", "Find an invoice by its number or the client — then record the payment"],
    ["sales", "Sales by day", "Daily takings incl. Yoco reversals — net income"],
    ["revenue", "Club earnings", "Courts + memberships + commission from coaches → coach → client → transaction"],
    ["bookings", "Bookings by day", "Every booking — client, service and coach"],
    ["approvals", "Refund requests", "Members asking for money back — opens the transaction to decide"],
    ["audit", "Court audit", "What was booked against what was seen on court — and the unbooked-court penalty"],
    ["activity", "Club activity", "Every payment, refund and adjustment"],
  ];
  function clubCur() { return (CLUB && CLUB.currency_code) || "ZAR"; }
  function renderMoney(section, sub) {
    if (section === "invoice") return moneyInvoice();
    if (section === "invoices") return moneyInvoices();
    if (section === "sales") return moneySales();
    if (section === "revenue") return moneyRevenue();
    // RETIRED 2026-08-09 — Club earnings now carries the settlement, so there is ONE screen. Old
    // links (and bookmarks) land on the coach's P&L, which is where those numbers live now.
    if (section === "coach-statement") return sub ? go("#/money/revenue/" + sub) : go("#/money/revenue");
    if (section === "bookings") return moneyBookings();
    if (section === "approvals") return moneyApprovals();
    // THE COURT AUDIT — Widgets.Timesheet, the same widget the reviewer uses in the coach app.
    if (section === "audit") {
      var th = el("div", {}); set(th);
      return window.Widgets.Timesheet.mount(th, { back: { label: "Money", hash: "#/money" },
        searchMembers: function (q) { return window.API.searchBookingMembers(q); } });
    }
    if (section === "activity") return moneyActivity();
    return moneyMenu();
  }
  // The month-scoped money band shared by the Money menu + "Earnings by service" — the SAME reconciling
  // fold the coach/client/person-360 use (CRMUI.statementFold): Billed − Discount − Written-off =
  // Invoiced ; Invoiced = Paid + Outstanding, then what the club keeps / owes. Fed by earningsByService.
  function clubMoneyBand(data) {
    var cur = data.currency || clubCur(), s = data.summary || {};
    var owedNow = s.total_owed_now_minor || 0, payouts = s.coach_payouts_due_minor || 0;
    var extra = [
      { label: "Club keeps", sub: "est. after coach pay", value_minor: s.club_keeps_minor, tone: "good" },
    ];
    if (payouts > 0) extra.push({ label: "Coach payouts due", sub: "to coaches now", value_minor: payouts });
    extra.push({ label: "Owed to the club", sub: "all unpaid, now", value_minor: owedNow, tone: owedNow > 0 ? "bad" : undefined });
    var mrr = s.mrr_minor || 0;
    var wrap = el("div", {}, [window.CRMUI.statementFold({ currency: cur, month: data.month, totals: s, extra: extra })]);
    wrap.appendChild(el("div", { class: "cf-muted", style: "margin-top:10px;font-size:.82rem", text: (s.active_members || 0) + " active member" + (s.active_members === 1 ? "" : "s") + (mrr ? " · " + money(mrr, cur) + " membership value" : "") }));
    return wrap;
  }
  function moneyMonthPager(onShift) {
    return el("div", { class: "cf-row", style: "gap:6px;align-items:center" }, [
      el("button", { class: "cf-btn cf-btn-sm cf-btn-ghost", text: "‹", onclick: function () { onShift(-1); } }),
      el("span", { style: "font-weight:600;min-width:104px;text-align:center", text: monthLabel(MONEY_MONTH || "") }),
      el("button", { class: "cf-btn cf-btn-sm cf-btn-ghost", text: "›", onclick: function () { onShift(1); } }),
    ]);
  }
  // The Money HOME = the reconciling money band (a quick glance) + the section menu. "Revenue per service"
  // opens the nested drill (moneyRevenue); the rest are the day/approval/activity surfaces.
  async function moneyMenu() {
    loading();
    var data = {};
    try { data = await window.AdminAPI.earningsByService(MONEY_MONTH); MONEY_MONTH = data.month || MONEY_MONTH; }
    catch (e) { data = {}; }
    var wrap = el("div", {});
    wrap.appendChild(el("div", { class: "cf-row", style: "justify-content:space-between;align-items:center;margin-bottom:10px" }, [
      el("h1", { style: "margin:0", text: "Money" }),
      moneyMonthPager(function (n) { MONEY_MONTH = addMonth(MONEY_MONTH || data.month, n); moneyMenu(); }),
    ]));
    wrap.appendChild(card([clubMoneyBand(data)]));
    wrap.appendChild(moneyActionsFooter());
    set(wrap);
  }
  // The nested REVENUE drill — the ONE shared Widgets.Earnings (admin scope = the whole club): service →
  // by coach/club → client → transactions → the shared record. The coach sees the SAME widget, their slice
  // (skipping the by-coach level). Reached from the Money menu; back returns there.
  function moneyRevenue() {
    var host = el("div", {});
    set(host);
    window.Widgets.Earnings.mount(host, {
      scope: { role: "admin" },
      title: "Club earnings",
      month: MONEY_MONTH,
      back: { label: "Money", hash: "#/money" },
      data: {
        club: function (month) { return window.AdminAPI.revenueClub(month).then(function (d) { MONEY_MONTH = d.month || MONEY_MONTH; return d; }); },
        coachPnl: function (coachId, month) { return window.AdminAPI.revenueCoach(coachId, month); },
        clients: function (opts) { return window.AdminAPI.earningsClients(opts); },
        txns: function (opts) { return window.AdminAPI.earningsTransactions(opts); },
      },
      onNavigate: function (t) {
        if (!t || !t.id) return;
        if (t.kind === "person") go("#/person/" + t.id);
        else if (t.kind === "class") go("#/class/" + t.id);
        else if (t.kind === "txn") go("#/txn/" + t.id);
        else go("#/event/" + t.id);
      },
      onRecordPayout: function (pnl, refresh) { recordPayoutModal(pnl, refresh); },
    });
  }
  // Record a club↔coach settlement (re-homed onto the coach P&L after the Settlement tab was retired).
  // A recorded payout nets the coach_ledger so the running balance reflects money actually moved.
  // A PAYOUT MUST SAY WHICH MONTH IT SETTLES, and the button was pressed from a month's card.
  // Without a period the ledger falls back to the day the cash moved, so July's commission paid on
  // 2 August credits AUGUST: July keeps showing the full amount still due, the owner pays it again,
  // and August carries a credit belonging to another month. Defaulting to the month on screen is
  // the whole point — the figure being settled is the one printed directly above the button.
  function recordPayoutModal(pnl, then) {
    var cur = pnl.currency || clubCur();
    var bal = pnl.ledger_balance_minor || 0;
    // Pay the PAY TO COACH figure of the month on screen — what was carried over plus this month,
    // less what has been paid. (The all-time balance includes LATER months and is not what to pay.)
    var stl = pnl.settlement || {};
    var due = (stl.closing_minor != null) ? stl.closing_minor : (stl.due_now_minor || 0);
    if (stl.closing_minor != null) bal = stl.closing_minor;
    var period = pnl.month || "";
    var m = modal("Record payout · " + (pnl.name || "Coach"));
    m.body.appendChild(el("p", { class: "cf-muted", style: "margin:0 0 12px;font-size:.86rem", text:
      (bal < 0 ? "Owed by coach: " : "Pay to coach: ") + money(Math.abs(bal), cur) + (bal === 0 ? " — settled" : "") +
      ". Recording a payout posts a ledger entry so the balance reflects money that actually moved." }));
    var dir = el("select", { class: "cf-input" }, [["club_to_coach", "Pay the coach"], ["coach_to_club", "Collect from the coach"], ["offset", "Offset / correction (no money moved)"]].map(function (o) {
      return el("option", { value: o[0], text: o[1], selected: o[0] === (bal >= 0 ? "club_to_coach" : "coach_to_club") });
    }));
    // Default the AMOUNT to the month's due-now, not the all-time balance: this button sits on the
    // settlement block, which exists to compute exactly what to pay for the month being viewed.
    var amt = el("input", { class: "cf-input", type: "number", step: "0.01",
                            value: (Math.abs(due || bal) / 100).toFixed(2) });
    var per = el("input", { class: "cf-input", type: "month", value: period });
    var meth = el("select", { class: "cf-input" }, [["eft", "EFT"], ["cash", "Cash"], ["offset", "Offset"]].map(function (o) { return el("option", { value: o[0], text: o[1] }); }));
    var ref = el("input", { class: "cf-input", placeholder: "Bank / reference (optional)" });
    var note = el("input", { class: "cf-input", placeholder: "Note (optional)" });
    m.body.appendChild(el("div", { class: "cf-field" }, [el("label", { text: "Direction" }), dir]));
    // SAY WHERE IT LANDS BEFORE IT IS SAVED. An offset carries its own sign (minus lowers what the club
    // owes, plus raises it), and a wrong direction used to show only after it had doubled the debt.
    var preview = el("div", { class: "cf-muted", style: "margin-top:4px;font-size:.86rem" });
    function balWord(v) { return v === 0 ? "settled" : (v < 0 ? "Owed by coach " : "Pay to coach ") + money(Math.abs(v), cur); }
    function deltaMinor() {
      var f = parseFloat(amt.value);
      if (isNaN(f)) return null;
      var c = Math.round(f * 100);
      return dir.value === "offset" ? c : (dir.value === "coach_to_club" ? Math.abs(c) : -Math.abs(c));
    }
    function showPreview() {
      var d = deltaMinor();
      preview.textContent = (dir.value === "offset" ? "Minus lowers what the club owes the coach, plus raises it. " : "")
        + (d ? "After this: " + balWord(bal + d) + "." : "");
    }
    dir.addEventListener("change", function () {
      // Switching to an offset starts from the entry that clears the balance, sign included.
      var f = parseFloat(amt.value);
      if (dir.value === "offset") amt.value = (-bal / 100).toFixed(2);
      else if (!isNaN(f)) amt.value = Math.abs(f).toFixed(2);
      showPreview();
    });
    amt.addEventListener("input", showPreview);
    m.body.appendChild(el("div", { class: "cf-field" }, [el("label", { text: "Amount" }), amt, preview]));
    showPreview();
    m.body.appendChild(el("div", { class: "cf-field" }, [
      el("label", { text: "Settles which month" }), per,
      el("div", { class: "cf-muted cf-tiny", style: "margin-top:4px", text:
        "The month this money is FOR — not the day it moved. July's commission paid in August still "
        + "settles July." }),
    ]));
    m.body.appendChild(el("div", { class: "cf-field" }, [el("label", { text: "Method" }), meth]));
    m.body.appendChild(el("div", { class: "cf-field" }, [el("label", { text: "Reference" }), ref]));
    m.body.appendChild(el("div", { class: "cf-field" }, [el("label", { text: "Note" }), note]));
    m.body.appendChild(el("div", { class: "cf-row", style: "justify-content:flex-end;gap:8px;margin-top:10px" }, [
      el("button", { class: "cf-btn", text: "Close", onclick: m.close }),
      el("button", { class: "cf-btn cf-btn-primary", text: "Record payout", onclick: function (ev) {
        var f = parseFloat(amt.value), isOffset = dir.value === "offset", btn = ev.currentTarget;
        if (isNaN(f) || Math.round(f * 100) === 0 || (!isOffset && f < 0)) {
          UI.toast(f < 0 ? "Only an offset can be negative." : "Enter a valid amount.", "warn"); return;
        }
        btn.disabled = true;   // one press, one payout: a second click while it saves recorded it twice
        window.AdminAPI.recordCoachPayout({ coach_user_id: pnl.coach_user_id, amount_minor: Math.round(f * 100), direction: dir.value, signed: isOffset, method: meth.value, reference: (ref.value.trim() || null), note: (note.value.trim() || null), period_label: (per.value || "").trim() || null })
          .then(function () { UI.toast("Payout recorded.", "info"); m.close(); (then || function () {})(); }, function (e) { btn.disabled = false; UI.toast(UI.errMsg(e), "error"); });
      } }),
    ]));
  }
  // The section menu (New invoice, Sales by day, Revenue per service, Bookings, Approvals, Activity).
  function moneyActionsFooter() {
    var c = card([]);
    var l = el("div", { class: "cf-list" });
    MONEY_SECTIONS.forEach(function (s) {
      var trailing = el("span", { class: "cf-muted", text: "›" });
      var row = el("div", { class: "cf-item cf-item-tap", onclick: function () { go("#/money/" + s[0]); } }, [
        el("div", { class: "cf-item-main" }, [el("div", { class: "cf-item-t", text: s[1] }), el("div", { class: "cf-item-s", text: s[2] })]),
        trailing,
      ]);
      l.appendChild(row);
      // Live pending-approvals badge (best-effort).
      if (s[0] === "approvals") {
        window.AdminAPI.refundRequests({ status: "pending" }).then(function (r) {
          var n = (r.requests || []).length;
          if (n) row.replaceChild(el("span", { class: "cf-chip held", text: n }), trailing);
        }, function () {});
      }
    });
    c.appendChild(l);
    return c;
  }

  // New invoice — an ad-hoc bill for a client: configured service(s) × how many, and/or a custom fee,
  // less an optional rand discount. Creates ONE owed order (settleable online) + emails the client a
  // pay link. NOT booked to the calendar; shows on their statement immediately (Widgets.ClientRecord).
  async function moneyInvoice() {
    loading();
    var people = [], services = [];
    try { people = (await window.AdminAPI.people()).people || []; } catch (e) {}
    try { services = (await window.AdminAPI.servicesList()).services || []; } catch (e) {}
    var cur = clubCur();
    // Flatten services → a flat list of pickable "service · duration · price" options (carry price_id so
    // the server re-derives the authoritative amount and categorises the statement line).
    var svcOpts = [];
    services.forEach(function (sv) {
      (sv.variations || []).forEach(function (v) {
        if (!v.price_id) return;
        var dur = v.duration_minutes ? (v.duration_minutes + " min") : "";
        svcOpts.push({ price_id: v.price_id, amount_minor: v.amount_minor,
          name: sv.name, label: sv.name + (dur ? " · " + dur : "") + " · " + money(v.amount_minor, cur) });
      });
    });

    function pname(pp) { return [pp.first_name, pp.surname].filter(Boolean).join(" ").trim() || pp.display_name || pp.email || "Client"; }
    var selectedClient = null;
    var lines = [];   // [{kind, price_id?, description, amount_minor, qty}]

    var wrap = el("div", {}, [backBar("Money", "#/money")]);
    wrap.appendChild(el("h1", { style: "margin:0 0 4px", text: "New invoice" }));
    wrap.appendChild(el("p", { class: "cf-muted", style: "margin:0 0 14px;font-size:.9rem",
      text: "Bill a client for a configured service (choose how many) or a custom fee, less an optional discount. It emails them a link to pay online and shows on their account right away — nothing is booked to the calendar." }));

    // ---- 1) Client ---------------------------------------------------------
    var searchInp = el("input", { class: "cf-input", placeholder: "Search client by name or email…" });
    var resultsBox = el("div", { class: "cf-list", style: "max-height:200px;overflow:auto" });
    var chosenBox = el("div", {});
    function renderChosen() {
      UI.clear(chosenBox);
      if (selectedClient) {
        searchInp.style.display = "none"; resultsBox.style.display = "none";
        chosenBox.appendChild(el("div", { class: "cf-item" }, [
          el("div", { class: "cf-item-main" }, [el("div", { class: "cf-item-t", text: selectedClient.name }), el("div", { class: "cf-item-s", text: selectedClient.email || "no email — can't be emailed a link" })]),
          el("button", { class: "cf-btn cf-btn-sm cf-btn-ghost", text: "Change", onclick: function () { selectedClient = null; searchInp.value = ""; UI.clear(resultsBox); renderChosen(); syncTotal(); searchInp.focus(); } }),
        ]));
      } else { searchInp.style.display = ""; resultsBox.style.display = ""; }
      syncTotal();
    }
    searchInp.addEventListener("input", function () {
      var q = searchInp.value.trim().toLowerCase(); UI.clear(resultsBox);
      if (q.length < 2) return;
      people.filter(function (pp) { return (pname(pp) + " " + (pp.email || "")).toLowerCase().indexOf(q) >= 0; }).slice(0, 12)
        .forEach(function (pp) {
          resultsBox.appendChild(el("div", { class: "cf-item cf-item-tap", onclick: function () { selectedClient = { user_id: pp.user_id, name: pname(pp), email: pp.email }; renderChosen(); } }, [
            el("div", { class: "cf-item-main" }, [el("div", { class: "cf-item-t", text: pname(pp) }), el("div", { class: "cf-item-s", text: pp.email || "" })]),
          ]));
        });
      if (!resultsBox.children.length) resultsBox.appendChild(el("div", { class: "cf-empty", style: "padding:8px", text: "No match." }));
    });
    wrap.appendChild(card([
      el("div", { class: "cf-pref-h", style: "margin-bottom:8px", text: "1 · Client" }),
      el("div", { class: "cf-field" }, [el("label", { text: "Who is this for?" }), searchInp, resultsBox, chosenBox]),
    ]));

    // ---- 2) Lines ----------------------------------------------------------
    var linesBox = el("div", { class: "cf-list" });
    function renderLines() {
      UI.clear(linesBox);
      if (!lines.length) { linesBox.appendChild(el("div", { class: "cf-empty", style: "padding:10px", text: "No items yet — add a service or a custom fee below." })); return; }
      lines.forEach(function (ln, i) {
        var lineTotal = (ln.amount_minor || 0) * (ln.qty || 1);
        linesBox.appendChild(el("div", { class: "cf-item" }, [
          el("div", { class: "cf-item-main" }, [
            el("div", { class: "cf-item-t", text: ln.description + (ln.qty > 1 ? "  × " + ln.qty : "") }),
            el("div", { class: "cf-item-s", text: money(ln.amount_minor, cur) + (ln.qty > 1 ? " each · " + money(lineTotal, cur) + " total" : "") + (ln.kind === "fee" ? " · custom fee" : "") }),
          ]),
          el("button", { class: "cf-btn cf-btn-sm cf-btn-ghost", text: "Remove", onclick: function () { lines.splice(i, 1); renderLines(); syncTotal(); } }),
        ]));
      });
    }

    // service adder
    var svcSel = el("select", { class: "cf-input" });
    if (svcOpts.length) svcOpts.forEach(function (o, i) { svcSel.appendChild(el("option", { value: String(i), text: o.label })); });
    else svcSel.appendChild(el("option", { value: "", text: "No priced services — add one in Setup" }));
    var svcQty = el("input", { class: "cf-input", type: "number", min: "1", step: "1", value: "1", style: "max-width:90px" });
    var addSvc = el("button", { class: "cf-btn cf-btn-sm cf-btn-primary", text: "Add service", onclick: function () {
      var o = svcOpts[parseInt(svcSel.value, 10)]; if (!o) { UI.toast("No service to add.", "warn"); return; }
      lines.push({ kind: "service", price_id: o.price_id, description: o.name, amount_minor: o.amount_minor, qty: Math.max(1, parseInt(svcQty.value, 10) || 1) });
      svcQty.value = "1"; renderLines(); syncTotal();
    } });

    // custom fee adder
    var feeDesc = el("input", { class: "cf-input", placeholder: "e.g. Restring, court light levy" });
    var feeAmt = el("input", { class: "cf-input", type: "number", min: "0", step: "0.01", placeholder: "0.00", style: "max-width:120px" });
    var addFee = el("button", { class: "cf-btn cf-btn-sm", text: "Add fee", onclick: function () {
      var d = (feeDesc.value || "").trim(); var minor = Math.round((parseFloat(feeAmt.value) || 0) * 100);
      if (!d) { UI.toast("Give the fee a description.", "warn"); return; }
      if (minor <= 0) { UI.toast("Enter an amount above zero.", "warn"); return; }
      lines.push({ kind: "fee", description: d, amount_minor: minor, qty: 1 });
      feeDesc.value = ""; feeAmt.value = ""; renderLines(); syncTotal();
    } });

    wrap.appendChild(card([
      el("div", { class: "cf-pref-h", style: "margin-bottom:8px", text: "2 · Items" }),
      linesBox,
      el("div", { style: "border-top:1px solid var(--line,#e6e9e2);margin:10px 0" }),
      el("div", { class: "cf-field" }, [el("label", { text: "Add a service" }),
        el("div", { class: "cf-row", style: "gap:8px;align-items:flex-end;flex-wrap:wrap" }, [
          el("div", { style: "flex:1;min-width:180px" }, [svcSel]),
          el("div", {}, [el("label", { class: "cf-muted cf-tiny", text: "How many" }), svcQty]),
          addSvc,
        ])]),
      el("div", { class: "cf-field", style: "margin-top:8px" }, [el("label", { text: "…or a custom fee" }),
        el("div", { class: "cf-row", style: "gap:8px;align-items:flex-end;flex-wrap:wrap" }, [
          el("div", { style: "flex:1;min-width:170px" }, [feeDesc]),
          el("div", {}, [el("label", { class: "cf-muted cf-tiny", text: "Amount" }), feeAmt]),
          addFee,
        ])]),
    ]));

    // ---- 3) Discount + total + generate -----------------------------------
    var discInp = el("input", { class: "cf-input", type: "number", min: "0", step: "0.01", placeholder: "0.00", style: "max-width:140px" });
    discInp.addEventListener("input", syncTotal);
    var subEl = el("span", { text: money(0, cur) });
    var totalEl = el("strong", { style: "font-size:1.15rem", text: money(0, cur) });
    function subtotalMinor() { return lines.reduce(function (a, ln) { return a + (ln.amount_minor || 0) * (ln.qty || 1); }, 0); }
    function discountMinor() { return Math.max(0, Math.round((parseFloat(discInp.value) || 0) * 100)); }
    var genBtn = el("button", { class: "cf-btn cf-btn-primary cf-btn-lg", text: "Generate & email invoice" });
    function syncTotal() {
      var sub = subtotalMinor(); var disc = Math.min(discountMinor(), sub); var tot = sub - disc;
      subEl.textContent = money(sub, cur);
      totalEl.textContent = money(tot, cur);
      genBtn.disabled = !(selectedClient && lines.length && tot > 0);
    }
    wrap.appendChild(card([
      el("div", { class: "cf-pref-h", style: "margin-bottom:8px", text: "3 · Discount & total" }),
      el("div", { class: "cf-field" }, [el("label", { text: "Discount (optional, in " + cur + ")" }), discInp]),
      el("div", { class: "cf-row", style: "justify-content:space-between;margin-top:6px" }, [el("span", { class: "cf-muted", text: "Subtotal" }), subEl]),
      el("div", { class: "cf-row", style: "justify-content:space-between;align-items:center;margin-top:4px" }, [el("span", { style: "font-weight:700", text: "Total to bill" }), totalEl]),
    ]));
    wrap.appendChild(el("div", { class: "cf-row", style: "justify-content:flex-end;margin-top:14px" }, [genBtn]));

    genBtn.addEventListener("click", async function () {
      if (!selectedClient) { UI.toast("Pick a client first.", "warn"); return; }
      if (!lines.length) { UI.toast("Add at least one item.", "warn"); return; }
      var body = {
        lines: lines.map(function (ln) { return ln.kind === "service"
          ? { price_id: ln.price_id, description: ln.description, qty: ln.qty }
          : { description: ln.description, amount_minor: ln.amount_minor, qty: ln.qty }; }),
        discount_minor: discountMinor(),
        reason: "Invoice",
      };
      genBtn.disabled = true; genBtn.textContent = "Generating…";
      try {
        var res = await window.AdminAPI.createInvoice(selectedClient.user_id, body);
        var amt = money(res.amount_minor, res.currency || cur);
        var emailed = res.emailed !== false && selectedClient.email;
        // Confirm with the invoice number + a way to view the professional PDF right away.
        var im = modal(res.invoice_number ? ("Invoice " + res.invoice_number) : "Invoice created");
        im.body.appendChild(el("p", { class: "cf-muted", style: "margin:0 0 12px", text:
          (emailed ? ("Invoice for " + amt + " emailed to " + selectedClient.email + ".")
                   : ("Invoice for " + amt + " created (no email on file).")) +
          " It's on " + selectedClient.name + "'s account to pay online, or by EFT using the banking details on the invoice." }));
        im.body.appendChild(el("div", { class: "cf-row", style: "justify-content:flex-end;gap:8px" }, [
          res.invoice_id ? el("button", { class: "cf-btn", text: "View invoice PDF", onclick: function () { UI.openAuthedFile("/api/billing/invoice/" + res.invoice_id + "/pdf", (res.invoice_number || "invoice") + ".pdf"); } }) : el("span"),
          el("button", { class: "cf-btn cf-btn-primary", text: "Go to client", onclick: function () { im.close(); go("#/person/" + selectedClient.user_id); } }),
        ]));
      } catch (e) { genBtn.disabled = false; genBtn.textContent = "Generate & email invoice"; UI.toast(UI.errMsg(e), "error"); }
    });

    renderLines(); renderChosen(); syncTotal();
    set(wrap);
  }


  async function moneySales() {
    loading();
    var data;
    try { data = await window.AdminAPI.salesByDay(MONEY_MONTH); }
    catch (e) { set(el("div", {}, [backBar("Money", "#/money"), el("div", { class: "cf-empty", text: UI.errMsg(e) })])); return; }
    MONEY_MONTH = data.month;
    var cur = data.currency || clubCur();
    var wrap = el("div", {});
    wrap.appendChild(backBar("Money", "#/money"));
    function shiftMonth(n) { MONEY_MONTH = addMonth(data.month, n); moneySales(); }
    wrap.appendChild(el("div", { class: "cf-row", style: "justify-content:space-between;align-items:center;margin-bottom:4px" }, [
      el("h1", { style: "margin:0", text: "Sales by day" }),
      el("div", { class: "cf-row", style: "gap:6px;align-items:center" }, [
        el("button", { class: "cf-btn cf-btn-sm cf-btn-ghost", text: "‹", onclick: function () { shiftMonth(-1); } }),
        el("span", { style: "font-weight:600;min-width:104px;text-align:center", text: monthLabel(data.month) }),
        el("button", { class: "cf-btn cf-btn-sm cf-btn-ghost", text: "›", onclick: function () { shiftMonth(1); } }),
      ]),
    ]));
    // Headline = NET income (gross − Yoco reversals). Show the breakdown when anything was reversed.
    var headTxt = (data.refunded_minor
      ? ("Net " + money(data.net_minor, cur) + "  ·  " + money(data.gross_minor, cur) + " gross − " + money(data.refunded_minor, cur) + " reversed")
      : ("Total " + money(data.total_minor, cur)))
      + " · " + (data.count || 0) + " transaction" + (data.count === 1 ? "" : "s");
    wrap.appendChild(el("div", { class: "cf-muted", style: "margin:-2px 0 4px;font-size:.9rem", text: headTxt }));
    // Online (Yoco) vs Cash/EFT split — both are real takings + both credit the coach; shown separately.
    if ((data.online_minor || 0) !== 0 || (data.offline_minor || 0) !== 0) {
      wrap.appendChild(el("div", { class: "cf-muted", style: "margin:0 0 12px;font-size:.84rem", text:
        money(data.online_minor || 0, cur) + " online (Yoco)  ·  " + money(data.offline_minor || 0, cur) + " cash / EFT" }));
    }
    var days = data.days || [];
    if (!days.length) wrap.appendChild(el("div", { class: "cf-empty", text: "No takings this month." }));
    else days.forEach(function (d) {
      var dayFig = el("div", { class: "cf-row", style: "gap:8px;align-items:baseline" }, [
        el("div", { style: "font-weight:600", text: money(d.net_minor != null ? d.net_minor : d.total_minor, cur) }),
      ]);
      if (d.refunded_minor) dayFig.insertBefore(el("span", { class: "cf-muted", style: "font-size:.8rem", text: money(d.gross_minor, cur) + " − " + money(d.refunded_minor, cur) }), dayFig.firstChild);
      wrap.appendChild(el("div", { class: "cf-row", style: "justify-content:space-between;align-items:center;margin:14px 2px 2px" }, [
        el("div", { style: "font-weight:700", text: dayLabel(d.date) }), dayFig,
      ]));
      // Per-day online vs cash/EFT split (only when both methods appear that day).
      if ((d.online_minor || 0) !== 0 && (d.offline_minor || 0) !== 0) {
        wrap.appendChild(el("div", { class: "cf-muted", style: "text-align:right;margin:0 2px 6px;font-size:.78rem", text:
          money(d.online_minor, cur) + " online · " + money(d.offline_minor, cur) + " cash/EFT" }));
      }
      var c = card([]), l = el("div", { class: "cf-list" });
      (d.sales || []).forEach(function (x) {
        var isRef = x.direction === "refund";
        var t = (["court", "lesson", "class"].indexOf(x.service_type) >= 0) ? x.service_type : "court";
        l.appendChild(el("div", { class: "cf-item cf-item-tap", onclick: function () { openSale(x); } }, [
          el("span", { class: "cf-chip " + (isRef ? "" : t), text: isRef ? "reversal" : x.service_type }),
          el("div", { class: "cf-item-main" }, [el("div", { class: "cf-item-t", text: x.client_name }), el("div", { class: "cf-item-s", text: (isRef ? "Refund · " : "") + (x.description || x.service_type) })]),
          el("span", { style: "font-weight:700" + (isRef ? ";color:#b4232a" : ""), text: money(x.amount_minor, cur) }),
        ]));
      });
      c.appendChild(l); wrap.appendChild(c);
    });
    set(wrap);
  }
  // Click-to-detail: EVERY sale opens its TRANSACTION RECORD (never a bare receipt) — a booking →
  // the event story, a class → its enrolment record, any other purchase (pack/membership/invoice) →
  // the purchase record. The receipt/print stays as an action INSIDE the record (golden rule).
  function openSale(x) {
    if (x.booking_id) go("#/event/" + x.booking_id);
    else if (x.enrolment_id) go("#/class/" + x.enrolment_id);
    else if (x.order_id) go("#/txn/" + x.order_id);
    else UI.toast("No detail available for this sale.", "warn");
  }

  // Bookings by day — the diary as a daily list (client · service · coach), one month at a time.
  // Sibling of Sales by day, but over the bookings themselves; each row drills to the SAME event
  // story widget (#/event/<id> → Widgets.TransactionDetail) — never a second booking sheet.
  async function moneyBookings() {
    loading();
    var data;
    try { data = await window.AdminAPI.bookingsByDay(MONEY_MONTH); }
    catch (e) { set(el("div", {}, [backBar("Money", "#/money"), el("div", { class: "cf-empty", text: UI.errMsg(e) })])); return; }
    MONEY_MONTH = data.month;
    var wrap = el("div", {});
    wrap.appendChild(backBar("Money", "#/money"));
    function shiftMonth(n) { MONEY_MONTH = addMonth(data.month, n); moneyBookings(); }
    wrap.appendChild(el("div", { class: "cf-row", style: "justify-content:space-between;align-items:center;margin-bottom:4px" }, [
      el("h1", { style: "margin:0", text: "Bookings by day" }),
      el("div", { class: "cf-row", style: "gap:6px;align-items:center" }, [
        el("button", { class: "cf-btn cf-btn-sm cf-btn-ghost", text: "‹", onclick: function () { shiftMonth(-1); } }),
        el("span", { style: "font-weight:600;min-width:104px;text-align:center", text: monthLabel(data.month) }),
        el("button", { class: "cf-btn cf-btn-sm cf-btn-ghost", text: "›", onclick: function () { shiftMonth(1); } }),
      ]),
    ]));
    var bt = data.by_type || {};
    wrap.appendChild(el("div", { class: "cf-muted", style: "margin:-2px 0 12px;font-size:.9rem", text: (data.count || 0) + " booking" + (data.count === 1 ? "" : "s") + " · " + (bt.court || 0) + " court · " + (bt.lesson || 0) + " lesson · " + (bt.class || 0) + " class" }));
    var days = data.days || [];
    if (!days.length) wrap.appendChild(el("div", { class: "cf-empty", text: "No bookings this month." }));
    else days.forEach(function (d) {
      wrap.appendChild(el("div", { class: "cf-row", style: "justify-content:space-between;align-items:center;margin:14px 2px 6px" }, [
        el("div", { style: "font-weight:700", text: dayLabel(d.date) }),
        el("div", { class: "cf-muted", style: "font-weight:600", text: d.count + " booking" + (d.count === 1 ? "" : "s") }),
      ]));
      var c = card([]), l = el("div", { class: "cf-list" });
      (d.bookings || []).forEach(function (x) {
        var t = (["court", "lesson", "class"].indexOf(x.booking_type) >= 0) ? x.booking_type : "court";
        var when = ""; try { when = UI.fmtTime(x.starts_at); } catch (e) {}
        // Subtitle mirrors the event-story convention: coach for a lesson, name for a class, court otherwise.
        var subj = x.booking_type === "lesson" ? (x.coach_name ? "with " + x.coach_name : "")
                 : x.booking_type === "class" ? (x.description || "")
                 : (x.court_name || "");
        var meta = [when, subj].filter(Boolean).join(" · ");
        l.appendChild(el("div", { class: "cf-item cf-item-tap", onclick: function () { go("#/event/" + x.booking_id); } }, [
          el("span", { class: "cf-chip " + t, text: x.booking_type }),
          el("div", { class: "cf-item-main" }, [el("div", { class: "cf-item-t", text: x.client_name }), el("div", { class: "cf-item-s", text: meta })]),
          UI.statusChip(x.status),
        ]));
      });
      c.appendChild(l); wrap.appendChild(c);
    });
    set(wrap);
  }
  function addMonth(ym, n) { try { var p = (ym || "").split("-"), d = new Date(parseInt(p[0], 10), parseInt(p[1], 10) - 1 + n, 1); return d.getFullYear() + "-" + (d.getMonth() + 1 < 10 ? "0" : "") + (d.getMonth() + 1); } catch (e) { return ym; } }
  function monthLabel(ym) { try { var p = ym.split("-"); return new Date(parseInt(p[0], 10), parseInt(p[1], 10) - 1, 1).toLocaleDateString("en-ZA", { month: "long", year: "numeric" }); } catch (e) { return ym; } }
  function dayLabel(iso) { try { return new Date(iso + "T12:00:00").toLocaleDateString("en-ZA", { weekday: "short", day: "numeric", month: "short" }); } catch (e) { return iso; } }
  async function moneyApprovals() {
    loading();
    var reqs = null;
    try { reqs = (await window.AdminAPI.refundRequests({ status: "pending" })).requests || []; } catch (e) {}
    var cur = clubCur();
    var wrap = el("div", {}, [backBar("Money", "#/money"), el("h1", { style: "margin:0 0 12px", text: "Refund requests" })]);
    // A FAILED read must never render as "nothing to decide" — that is a false all-clear on money.
    if (reqs === null) {
      wrap.appendChild(card([el("div", { class: "cf-empty", text: "Couldn't load refund requests. Reload to try again." })]));
      set(wrap); return;
    }
    // THE QUEUE IS AN INBOX, NOT A SECOND PLACE THAT MOVES MONEY. Deciding used to happen here
    // through window.prompt/confirm, a surface with no order context, no payment history and no
    // audit trail — so when the gateway refused, there was nowhere to go and nothing to see. Each
    // row now opens the transaction record, which already owns every money action for an order.
    wrap.appendChild(card([window.CRMUI.lineItems(reqs.map(function (r) { return Object.assign({}, r, { gross_minor: (r.amount_minor != null ? r.amount_minor : r.order_amount_minor) }); }), {
      currency: cur,
      empty: "Nothing waiting for a decision. 🎉",
      label: function (it) { return it.requester_name || "A member"; },
      sub: function (it) { return [it.item_description || "Order", it.reason ? "“" + it.reason + "”" : "", "Tap to review"].filter(Boolean).join(" · "); },
      onClick: function (it) { go("#/txn/" + it.order_id); },
    })]));
    set(wrap);
  }

  async function moneyActivity() {
    loading();
    var activity = [];
    try { activity = (await window.AdminAPI.activity(150)).activity || []; } catch (e) {}
    var wrap = el("div", {}, [backBar("Money", "#/money"), el("h1", { style: "margin:0 0 12px", text: "Club activity" })]);
    wrap.appendChild(card([window.CRMUI.activityFeed(activity, { empty: "No activity yet." })]));
    set(wrap);
  }

  // APPROVE goes through THE refund modal (amount + note + cancel, validated against what's actually
  // refundable) rather than window.prompt/confirm, which could neither show a figure nor let you
  // change one — so a part-refund was impossible from here. DECLINE moves no money, so a prompt is
  // still the right weight for it.
  async function decideRefund(rq, action, then, charge) {
    if (action === "approve") {
      var ch = charge || { amount_minor: rq.amount_minor, paid_minor: rq.amount_minor,
                           refunded_minor: 0, currency: rq.currency_code || clubCur() };
      refundModal(rq.order_id, ch, then || moneyApprovals, { request: rq });
      return;
    }
    var note = window.prompt("Decline this request? Reason (shown to the member):", "");
    if (note === null) return;
    try {
      await window.AdminAPI.declineRefundRequest(rq.id, { note: note });
      UI.toast("Declined.", "info"); (then || moneyApprovals)();
    } catch (e) { UI.toast(UI.errMsg(e), "error"); }
  }

  // ---- DIARY (standard calendar: Day / Week / Month + court & coach filters, default today) --
  async function ensureDiaryLists() {
    if (DIARY_LISTS) return DIARY_LISTS;
    var courts = [], coaches = [];
    try { courts = ((await window.AdminAPI.resources()).resources || []).filter(function (r) { return r.kind === "court" && r.is_active !== false; }); } catch (e) {}
    try { coaches = (await window.AdminAPI.coaches()).coaches || []; } catch (e) {}
    DIARY_LISTS = { courts: courts, coaches: coaches };
    return DIARY_LISTS;
  }
  // Book a client in (owner/admin) — pick the client, then the SAME booking widget (window.BookFlow)
  // in on-behalf mode with NO coach lock, so the owner PICKS which coach the lesson is with (e.g.
  // Allon). Skips Yoco (collect at court / the client's pack / account); auto-routes to their pack.
  async function adminBookForClient(backdate) {
    if (!window.BookFlow) { UI.toast("Booking module still loading — try again in a moment.", "warn"); return; }
    var m = UI.modal(backdate ? "Log a past session" : "Book a client in");
    var selected = null, people = [];
    try { people = (await window.AdminAPI.people()).people || []; } catch (e) {}
    var searchInp = el("input", { class: "cf-input", placeholder: "Search client by name or email…" });
    var resultsBox = el("div", { class: "cf-list", style: "max-height:200px;overflow:auto" });
    var chosenBox = el("div", {});
    var guest = el("input", { class: "cf-input", placeholder: "Guest name (walk-in, no account)" });
    function pname(pp) { return [pp.first_name, pp.surname].filter(Boolean).join(" ").trim() || pp.display_name || pp.email || "Client"; }
    function renderChosen() {
      UI.clear(chosenBox);
      if (selected) {
        searchInp.style.display = "none"; resultsBox.style.display = "none"; guest.disabled = true;
        chosenBox.appendChild(el("div", { class: "cf-item" }, [
          el("div", { class: "cf-item-main" }, [el("div", { class: "cf-item-t", text: selected.name }), el("div", { class: "cf-item-s", text: selected.email || "—" })]),
          el("button", { class: "cf-btn cf-btn-sm cf-btn-ghost", text: "Change", onclick: function () { selected = null; searchInp.value = ""; UI.clear(resultsBox); renderChosen(); searchInp.focus(); } }),
        ]));
      } else { searchInp.style.display = ""; resultsBox.style.display = ""; guest.disabled = false; }
    }
    searchInp.addEventListener("input", function () {
      var q = searchInp.value.trim().toLowerCase(); UI.clear(resultsBox);
      if (q.length < 2) return;
      var hits = people.filter(function (pp) { return (pname(pp) + " " + (pp.email || "")).toLowerCase().indexOf(q) >= 0; }).slice(0, 12);
      if (!hits.length) { resultsBox.appendChild(el("div", { class: "cf-empty", style: "padding:8px", text: "No match — or use a guest name below." })); return; }
      hits.forEach(function (pp) {
        resultsBox.appendChild(el("div", { class: "cf-item cf-item-tap", onclick: function () { selected = { user_id: pp.user_id, name: pname(pp), email: pp.email }; renderChosen(); } }, [
          el("div", { class: "cf-item-main" }, [el("div", { class: "cf-item-t", text: pname(pp) }), el("div", { class: "cf-item-s", text: pp.email || "" })]),
        ]));
      });
    });
    m.body.appendChild(el("p", { class: "cf-muted", style: "margin:0 0 8px;font-size:.85rem", text: backdate
      ? "Pick the client, then the coach, lesson/class, the DAY it happened, time and payment — it bills them and credits the coach, without touching the calendar."
      : "Pick the client, then choose the coach, service, time and payment on the next screen — the same booking flow clients use." }));
    m.body.appendChild(el("div", { class: "cf-field" }, [el("label", { text: "Client" }), searchInp, resultsBox, chosenBox]));
    m.body.appendChild(el("div", { class: "cf-field" }, [el("label", { text: "…or guest name (walk-in, no account)" }), guest]));
    m.body.appendChild(el("div", { class: "cf-row", style: "justify-content:flex-end;gap:8px;margin-top:10px" }, [
      el("button", { class: "cf-btn", text: "Close", onclick: m.close }),
      el("button", { class: "cf-btn cf-btn-primary", text: "Continue →", onclick: function () {
        var onBehalf = null;
        if (selected && selected.email) onBehalf = { name: selected.name, email: selected.email, user_id: selected.user_id };
        else if (guest.value.trim()) onBehalf = { name: guest.value.trim() };
        else { UI.toast("Pick a client, or enter a guest name.", "warn"); return; }
        m.close();
        window.BookFlow.start(principal, "lesson", {
          onBehalf: onBehalf,                       // NO coachLock → the owner picks the coach
          backdate: !!backdate,                     // BACK-CAPTURE: log a lesson/class that already happened
          backTo: "#/diary",
          onDone: function () { location.hash = "#/diary"; route(); },
          loadPackages: function (uid, coachId) { return window.AdminAPI.clientPackages(uid, coachId).then(function (r) { return (r && r.packages) || []; }); },
        });
      } }),
    ]));
    renderChosen();
  }

  // Diary — the shared Calendar widget (Widgets.Calendar) over the whole club (court + coach
  // filters), plus a Classes tab. FRONTEND-STANDARDISATION Wave 5. Router passes an optional date.
  // Block time (time-off) — mark a court or coach unavailable so nothing can be booked in that slot
  // (ported from the retired classic diary; the coach app has the same for a coach's own resource).
  async function blockTimeModal(dateKey) {
    var lists = await ensureDiaryLists();
    var coachName = {};
    (lists.coaches || []).forEach(function (c) { coachName[c.user_id] = c.display_name || [c.first_name, c.surname].filter(Boolean).join(" ") || c.email; });
    var resources = [];
    try { resources = ((await window.AdminAPI.resources()).resources || []).filter(function (r) { return (r.kind === "court" || r.kind === "coach") && r.is_active !== false; }); } catch (e) {}
    var m = modal("Block time (time-off)");
    if (!resources.length) { m.body.appendChild(el("div", { class: "cf-empty", text: "No courts or coaches to block." })); return; }
    var resSel = el("select", { class: "cf-input" }, resources.map(function (r) {
      return el("option", { value: r.id, text: r.kind === "coach" ? "Coach · " + (coachName[r.coach_user_id] || r.name || "Coach") : "Court · " + (r.name || "Court") });
    }));
    var day = dateKey || UI.dateKey(new Date());
    var s = el("input", { class: "cf-input", type: "datetime-local", value: day + "T09:00" });
    var e = el("input", { class: "cf-input", type: "datetime-local", value: day + "T10:00" });
    var reason = el("input", { class: "cf-input", placeholder: "Reason (e.g. maintenance, holiday) — optional" });
    m.body.appendChild(el("p", { class: "cf-muted", style: "margin:0 0 10px;font-size:.85rem", text: "Mark a court or coach unavailable — it blocks any booking in that window (no double-book)." }));
    m.body.appendChild(el("div", { class: "cf-field" }, [el("label", { text: "Resource" }), resSel]));
    m.body.appendChild(el("div", { class: "cf-field" }, [el("label", { text: "From" }), s]));
    m.body.appendChild(el("div", { class: "cf-field" }, [el("label", { text: "To" }), e]));
    m.body.appendChild(el("div", { class: "cf-field" }, [el("label", { text: "Reason" }), reason]));
    m.body.appendChild(el("div", { class: "cf-row", style: "justify-content:flex-end;gap:8px;margin-top:10px" }, [
      el("button", { class: "cf-btn", text: "Close", onclick: m.close }),
      el("button", { class: "cf-btn cf-btn-primary", text: "Block time", onclick: function () {
        if (!resSel.value || !s.value || !e.value) { UI.toast("Pick a resource + from/to.", "warn"); return; }
        if (new Date(e.value) <= new Date(s.value)) { UI.toast("The 'to' time must be after 'from'.", "warn"); return; }
        window.API.timeOff({ resource_id: resSel.value, starts_at: new Date(s.value).toISOString(), ends_at: new Date(e.value).toISOString(), reason: (reason.value.trim() || "blocked") })
          .then(function () { UI.toast("Time blocked.", "info"); m.close(); renderDiary(dateKey); }, function (er) { UI.toast(UI.errMsg(er), "error"); });
      } }),
    ]));
  }
  async function renderDiary(dateKey) {
    loading();
    var lists = await ensureDiaryLists();
    var wrap = el("div", {});
    wrap.appendChild(el("div", { class: "cf-row", style: "justify-content:space-between;align-items:center;margin:0 0 8px" }, [
      el("h1", { style: "margin:0", text: "Diary" }),
      el("div", { class: "cf-row", style: "gap:6px" }, [
        el("button", { class: "cf-btn cf-btn-sm", text: "Block time", onclick: function () { blockTimeModal(dateKey); } }),
        el("button", { class: "cf-btn cf-btn-sm", text: "Log past", onclick: function () { adminBookForClient(true); } }),
        el("button", { class: "cf-btn cf-btn-sm cf-btn-primary", text: "+ Book a client", onclick: function () { adminBookForClient(false); } }),
      ]),
    ]));
    function seg(k, label) { return el("button", { class: DIARY_TAB === k ? "on" : "", text: label, onclick: function () { DIARY_TAB = k; renderDiary(dateKey); } }); }
    wrap.appendChild(el("div", { class: "cf-segment cf-seg-lg" }, [seg("diary", "Calendar"), seg("classes", "Classes")]));
    var body = el("div", {});
    wrap.appendChild(body);
    set(wrap);
    if (DIARY_TAB === "classes") { renderDiaryClasses(body); return; }
    window.Widgets.Calendar.mount(body, {
      date: dateKey || UI.dateKey(new Date()),
      grid: true,                 // Day view = the resource-timeline grid (blocks drill to the event story)
      filterBar: {
        courts: (lists.courts || []).map(function (c) { return { id: c.id, name: c.name || "Court" }; }),
        coaches: (lists.coaches || []).map(function (c) { return { id: c.user_id, name: c.display_name || [c.first_name, c.surname].filter(Boolean).join(" ") || c.email }; }),
      },
      data: { events: function (r) { return window.API.master({ date_from: r.from, date_to: r.to }).then(function (x) { return x.events || []; }); } },
      onNavigate: function (ev) {
        if (!ev || !ev.id) return;
        // A CLASS session on the calendar opens its ROSTER (enrolled clients + check-in/no-show);
        // a booking opens the transaction/event story.
        if (ev.kind === "class" || ev.booking_type === "class") go("#/roster/" + ev.id);
        else go("#/event/" + ev.id);
      },
      onRemoveBlock: function (ev) { removeBlockConfirm(ev, dateKey); },
    });
  }
  // Tap a time-off block on the diary → confirm + remove it (frees the window for bookings again).
  function removeBlockConfirm(ev, dateKey) {
    var when = ""; try { when = window.UI.fmtRange(ev.starts_at, ev.ends_at); } catch (e) {}
    if (!window.confirm("Remove this block on " + (ev.resource_name || "the resource") + (when ? " (" + when + ")" : "") + "?\n\nBookings will be allowed in that window again.")) return;
    window.API.deleteTimeOff(ev.time_off_id || ev.id).then(
      function () { UI.toast("Block removed.", "info"); renderDiary(dateKey); },
      function (e) { UI.toast(UI.errMsg(e), "error"); });
  }

  // The class ROSTER page — click a class on the calendar → the list of enrolled clients, each with
  // Check-in / No-show (reuses AdminAPI.classRoster + classAttendance). A player drills to their record.
  function renderRoster(sessionId) {
    loading();
    function rosterRow(p) {
      var chip = p.status === "attended" ? el("span", { class: "cf-chip confirmed", text: "Checked in" })
               : p.status === "no_show" ? el("span", { class: "cf-chip cf-btn-danger", text: "No-show" })
               : el("span", { class: "cf-chip held", text: "Enrolled" });
      var mark = function (attended) {
        window.AdminAPI.classAttendance(sessionId, { user_id: p.user_id, attended: attended })
          .then(function () { UI.toast(attended ? "Checked in." : "Marked no-show.", "info"); renderRoster(sessionId); },
                function (e) { UI.toast(UI.errMsg(e), "error"); });
      };
      var acts = el("div", { class: "cf-row", style: "gap:6px" });
      if (p.status !== "attended") acts.appendChild(el("button", { class: "cf-btn cf-btn-sm cf-btn-primary", text: "Check in", onclick: function () { mark(true); } }));
      if (p.status !== "no_show") acts.appendChild(el("button", { class: "cf-btn cf-btn-sm cf-btn-ghost", text: "No-show", onclick: function () { mark(false); } }));
      // Take a client OUT of the class (they called to cancel). Not offered once they are checked in.
      if (p.status === "enrolled") acts.appendChild(el("button", { class: "cf-btn cf-btn-sm cf-btn-danger", text: "Remove", onclick: function () {
        if (!window.confirm("Remove " + (p.name || "this player") + " from the class? Their seat is freed and an unpaid charge is cancelled.")) return;
        window.API.cancelEnrolment(sessionId, { user_id: p.user_id })
          .then(function () { UI.toast("Removed from the class.", "info"); renderRoster(sessionId); },
                function (e) { UI.toast(UI.errMsg(e), "error"); });
      } }));
      // PAYMENT STATE, always visible. An unpaid seat used to look identical to a settled one here,
      // which is how classes got delivered unpaid. `unpaid` is the server's single flag; the label
      // wording is single-sourced server-side so no two surfaces can disagree.
      var pay = p.payment_label
        ? el("span", { class: "cf-chip" + (p.unpaid ? " cf-btn-danger" : ""), text: p.payment_label })
        : null;
      var main = el("div", { class: "cf-item-main" + (p.user_id ? " cf-item-tap" : "") }, [
        el("div", { class: "cf-item-t", text: p.name || p.email || "Player" }),
        el("div", { class: "cf-item-s", text: [p.email, p.phone].filter(Boolean).join(" · ") || "—" }),
        p.unpaid ? el("div", { class: "cf-item-s", style: "color:var(--danger,#b3261e);font-weight:600",
                               text: "Not paid — checking in will put this on their statement." }) : null,
      ].filter(Boolean));
      if (p.user_id) main.addEventListener("click", function () { go("#/person/" + p.user_id); });
      return el("div", { class: "cf-item" }, [main,
        el("div", { class: "cf-row", style: "gap:8px;align-items:center" },
           [pay, chip, acts].filter(Boolean))]);
    }
    window.AdminAPI.classRoster(sessionId).then(function (r) {
      var sess = r.session || {}, enrolled = r.enrolled || [], waitlisted = r.waitlisted || [];
      var when = "";
      try { when = UI.fmtDate(sess.starts_at) + " · " + UI.fmtTime(sess.starts_at) + "–" + UI.fmtTime(sess.ends_at); } catch (e) {}
      var present = enrolled.filter(function (p) { return p.status === "attended"; }).length;
      var wrap = el("div", {}, [backBar("Diary", "#/diary")]);
      wrap.appendChild(card([
        el("h1", { style: "margin:0 0 2px;font-size:1.25rem", text: sess.class_name || "Class" }),
        el("div", { class: "cf-muted", text: [when, sess.coach_name].filter(Boolean).join(" · ") || "" }),
        el("div", { class: "cf-muted", style: "margin-top:4px;font-size:.85rem", text:
          enrolled.length + " enrolled" + (sess.capacity ? " / " + sess.capacity : "") +
          " · " + present + " checked in" + (waitlisted.length ? " · " + waitlisted.length + " waitlisted" : "") }),
      ]));
      var lc = card([el("h2", { style: "margin:0 0 8px;font-size:1.05rem", text: "Enrolled" })]);
      var list = el("div", { class: "cf-list" });
      if (!enrolled.length) list.appendChild(el("div", { class: "cf-empty", text: "No one enrolled yet." }));
      enrolled.forEach(function (p) { list.appendChild(rosterRow(p)); });
      lc.appendChild(list);
      wrap.appendChild(lc);
      if (waitlisted.length) {
        var wl = card([el("h2", { style: "margin:0 0 8px;font-size:1.05rem", text: "Waitlist" })]);
        var wlist = el("div", { class: "cf-list" });
        waitlisted.forEach(function (p) { wlist.appendChild(el("div", { class: "cf-item" }, [el("div", { class: "cf-item-main" }, [el("div", { class: "cf-item-t", text: p.name || p.email || "Player" }), el("div", { class: "cf-item-s", text: "Waitlisted" })])])); });
        wl.appendChild(wlist); wrap.appendChild(wl);
      }
      set(wrap);
    }, function (e) { set(el("div", {}, [UI.pageHeader("Roster", "Diary", "#/diary"), el("div", { class: "cf-empty", text: UI.errMsg(e) })])); });
  }

  async function renderDiaryClasses(box) {
    UI.clear(box);
    box.appendChild(el("div", { class: "cf-loading", text: "Loading classes…" }));
    try { await ensureClassDeps(); } catch (e) { UI.clear(box); box.appendChild(el("div", { class: "cf-empty", text: UI.errMsg(e) })); return; }
    // Coaches power the admin coach picker on the class create/edit form (a class must have a coach).
    var COACHES = [];
    try { COACHES = ((await window.AdminAPI.coaches()).coaches || []).map(function (c) { return { user_id: c.user_id || c.id, name: c.display_name || [c.first_name, c.surname].filter(Boolean).join(" ").trim() || c.email }; }); } catch (e) {}
    UI.clear(box);
    box.appendChild(el("div", { class: "cf-row", style: "margin:8px 0" }, [
      el("button", { class: "cf-btn cf-btn-sm cf-btn-primary", text: "＋ New class", onclick: function () { window.ClassUI.openClassForm({ api: window.AdminAPI, coaches: COACHES, title: "New class", onSaved: function () { renderDiaryClasses(box); } }); } }),
    ]));
    var listBox = el("div", {}), sessBox = el("div", {});
    box.appendChild(listBox); box.appendChild(sessBox);
    try {
      var r = await window.AdminAPI.classes();
      UI.clear(listBox);
      window.ClassUI.renderClassList({
        host: listBox, classes: r.classes || [],
        onEdit: function (c) { window.ClassUI.openClassForm({ api: window.AdminAPI, coaches: COACHES, title: "Edit class", cls: c, onSaved: function () { renderDiaryClasses(box); } }); },
        onSchedule: function (c) { window.ClassUI.openScheduleForm({ api: window.AdminAPI, cls: { resource_id: c.resource_id, name: c.name, capacity: c.capacity, duration_minutes: c.duration_minutes, court_resource_ids: c.court_resource_ids }, onSaved: function () { renderDiaryClasses(box); } }); },
        onSessions: function (c) { UI.clear(sessBox); sessBox.appendChild(el("div", { style: "margin-top:14px" }, [el("h3", { style: "margin:0 0 6px", text: "Sessions · " + (c.name || "Class") }), el("div", { id: "adm-cls-sessions" })])); window.ClassUI.renderSessions({ api: window.AdminAPI, cls: { resource_id: c.resource_id, name: c.name, capacity: c.capacity }, host: document.getElementById("adm-cls-sessions") }); },
      });
    } catch (e) { UI.clear(listBox); listBox.appendChild(el("div", { class: "cf-empty", text: UI.errMsg(e) })); }
  }
  // ---- EVENT STORY (the ONE shared god-view — Home/People/Money/Diary all drill here) ------
  var TYPE_LABEL = { court: "Court", lesson: "Lesson", class: "Class" };
  function typeLabel(t) { return TYPE_LABEL[t] || "Session"; }
  function timeRange(b) { try { return UI.fmtTime(b.starts_at) + "–" + UI.fmtTime(b.ends_at); } catch (e) { return ""; } }
  var kv = window.UI.kv;   // shared (Wave 1)

  // The ONE shared transaction detail (Widgets.TransactionDetail). Admin wires the god-view action
  // handlers; the widget renders. The modals below (timeModal/deskPay/refund/reassign) are the admin
  // action UIs those handlers open. (FRONTEND-STANDARDISATION Wave 2.)
  // A game, for the OWNER. The SAME Widgets.Game the client app renders (the golden rule) — the
  // difference is config, not a second view.
  //
  // The owner's question is not a player's. A player asks "who else is coming?"; the owner asks
  // "is somebody about to walk onto a court nobody has paid for?" — and Games & invitations answers
  // that at the LIST level (an `owed` column) while the booking record could not answer it at the
  // DETAIL level: Widgets.TransactionDetail renders `players` as a bare name list, so it can tell you
  // a court is owed R80 but never WHICH seat owes it or who is covered by a membership.
  //
  // DELIBERATELY NOT WIRED: join / leave / invite / pay / result / playAgain. The owner is not in the
  // game — the server refuses all of them anyway (`can.*` is false because `im_in` is false), so
  // wiring them would only render buttons that 403. And `post` is omitted so **chat is READ-ONLY**:
  // reading a members' conversation for support is a defensible staff power, joining it uninvited is
  // not, and the widget already hides its composer when no `post` handler is supplied.
  function renderGame(id) {
    var wrap = el("div", {});
    wrap.appendChild(backBar("Games & invitations", "#/setup/games"));
    var host = el("div", {});
    wrap.appendChild(host);
    set(wrap);
    window.Widgets.Game.mount(host, {
      id: id,
      me: null,                     // the owner is not a player — nothing should render as "You"
      data: {
        get: function (gid) { return window.API.game(gid); },
        chat: function (gid) { return window.API.gameChat(gid); },
      },
      actions: {},
      // The money, receipts, refunds and audit log all stay on the booking record — this widget
      // deliberately does not duplicate them.
      onNavigate: function (n) { if (n.kind === "booking") go("#/event/" + n.id); },
    });
  }

  function renderEvent(id) {
    var host = el("div", {});
    set(host);
    window.Widgets.TransactionDetail.mount(host, {
      role: "admin",
      scope: { id: id },
      fields: { showCoach: true, showNotes: true },
      data: { get: function (i) { return window.AdminAPI.bookingStory(i).then(function (r) { return r.booking; }); } },
      chargeActions: window.CRMUI.chargeActions(),
      onNavigate: function (t) { if (t.kind === "person") go("#/person/" + t.id); },
      actions: {
        mark_completed: { done: "Marked completed.", run: function (b) { return window.API.setBookingStatus(b.id, { status: "completed" }); } },
        mark_no_show: { done: "Marked no-show.", run: function (b) { return window.API.setBookingStatus(b.id, { status: "no_show" }); } },
        // Reschedule = the ONE shared CRMUI.rescheduleModal (adds the court picker staff asked for).
        // timeModal stays for PROPOSE — proposing a time to a client is a different capability.
        reschedule: { manual: true, run: function (b) { CRMUI.rescheduleModal({ booking: b, onDone: function () { renderEvent(id); } }); } },
        reassign_coach: { manual: true, run: function (b) { reassignModal(b, function () { renderEvent(id); }); } },
        add_player: { manual: true, run: function (b) { window.CRMUI.addLessonPlayerModal({ searchFn: function (q) { return window.API.searchBookingMembers(q); }, onSubmit: function (payload) { return window.API.addBookingPlayer(b.id, payload); }, onDone: function () { renderEvent(id); } }); } },
        cancel: { tone: "danger", back: true, confirm: "Cancel this booking and free the slot?", done: "Cancelled.", run: function (b) { return window.API.cancelBooking(b.id, { reason: "admin cancelled" }); } },
        add_to_calendar: { manual: true, run: function (b) { addToCalendar(b.ics_url); } },
        desk_pay: { manual: true, run: function (b) { deskPayModal(b.order_id, b.charge, function () { renderEvent(id); }); } },
        refund: { manual: true, run: function (b) { refundModal(b.order_id, b.charge, function () { renderEvent(id); }); } },
        unreceipt: unreceiptAction(function (b) { return b.order_id; }),
        void: { confirm: "Void this charge (a mistake)? It drops off the client's statement.", done: "Voided.", run: function (b) { return window.AdminAPI.voidOrder(b.order_id, { write_off: false }); } },
        write_off: { tone: "danger", confirm: "Write off (forgive) this charge? No money is collected.", done: "Written off.", run: function (b) { return window.AdminAPI.voidOrder(b.order_id, { write_off: true }); } },
        collect: { done: "Marked collected.", run: function (b) { return window.AdminAPI.arrearsCollected(b.arrears.id); } },
        discount: { manual: true, run: function (b) { var v = window.prompt("New coaching amount (e.g. 250.00):", ((b.arrears.gross_minor || 0) / 100).toFixed(2)); if (v === null) return; var f = parseFloat(v); if (isNaN(f) || f < 0) { UI.toast("Enter a valid amount.", "warn"); return; } window.AdminAPI.arrearsAdjust(b.arrears.id, { gross_minor: Math.round(f * 100) }).then(function () { UI.toast("Discounted.", "info"); renderEvent(id); }, function (e) { UI.toast(UI.errMsg(e), "error"); }); } },
        write_off_coaching: { tone: "danger", manual: true, run: function (b) { var r = window.prompt("Write off this coaching charge? Reason (shown to coach & client):", ""); if (r === null) return; window.AdminAPI.arrearsAdjust(b.arrears.id, { status: "written_off", reason: r }).then(function () { UI.toast("Written off.", "info"); renderEvent(id); }, function (e) { UI.toast(UI.errMsg(e), "error"); }); } },
      },
    });
  }

  // The admin PURCHASE record — a standalone order (pack / membership / ad-hoc invoice) shown in the
  // SAME TransactionDetail widget (money card + audit log + actions), fed by order_story. This is where
  // a package/membership event drills to now (instead of a read-only receipt), so it can be voided/
  // cancelled/refunded/marked-paid with the full audit trail beneath it.
  // A pending refund REQUEST is shown on the record it belongs to, so the decision is made where the
  // money, the payment history and the audit trail already are. Approve runs the same gateway refund
  // the "Refund" action does; Decline moves no money.
  function refundRequestBanner(rq, orderId) {
    var cur = clubCur();
    var amt = (rq.amount_minor != null ? rq.amount_minor : rq.order_amount_minor);
    return card([
      el("div", { class: "cf-row", style: "gap:8px;align-items:center;margin-bottom:6px" }, [
        el("span", { class: "cf-chip held", text: "Decision needed" }),
        el("strong", { text: "Refund requested · " + money(amt, cur) }),
      ]),
      el("div", { class: "cf-muted", style: "font-size:.9rem", text:
        [(rq.requester_name || rq.requester_email || "A member") + " asked for this back",
         rq.reason ? "“" + rq.reason + "”" : ""].filter(Boolean).join(" · ") }),
      el("div", { class: "cf-row", style: "gap:8px;margin-top:10px" }, [
        el("button", { class: "cf-btn cf-btn-primary", type: "button", text: "Approve & refund",
          onclick: function () { decideRefund(rq, "approve", function () { renderTxn(orderId); }); } }),
        el("button", { class: "cf-btn cf-btn-danger", type: "button", text: "Decline",
          onclick: function () { decideRefund(rq, "decline", function () { renderTxn(orderId); }); } }),
      ]),
    ]);
  }

  async function renderTxn(orderId) {
    var pend = null;
    try {
      var rr = (await window.AdminAPI.refundRequests({ status: "pending" })).requests || [];
      pend = rr.filter(function (r) { return String(r.order_id) === String(orderId); })[0] || null;
    } catch (e) {}
    var host = el("div", {});
    var wrap = el("div", {});
    if (pend) wrap.appendChild(refundRequestBanner(pend, orderId));
    wrap.appendChild(host);
    set(wrap);
    window.Widgets.TransactionDetail.mount(host, {
      role: "admin",
      scope: { id: orderId },
      fields: { showCoach: false, showNotes: true },
      data: { get: function (i) { return window.AdminAPI.orderRecord(i).then(function (r) { return r.booking; }); } },
      onNavigate: function (t) { if (t.kind === "person") go("#/person/" + t.id); },
      actions: {
        desk_pay: { manual: true, run: function (b) { deskPayModal(b.order_id, b.charge, function () { renderTxn(orderId); }); } },
        refund: { manual: true, run: function (b) { refundModal(b.order_id, b.charge, function () { renderTxn(orderId); }); } },
        unreceipt: unreceiptAction(function (b) { return b.order_id; }),
        void: { tone: "danger", back: true, confirm: "Cancel & void this purchase? It's removed from the client's statement, and any linked membership or pack is cancelled.", done: "Cancelled.", run: function (b) { return window.AdminAPI.voidOrder(b.order_id, { write_off: false }); } },
        write_off: { tone: "danger", confirm: "Write off (forgive) this charge? No money is collected.", done: "Written off.", run: function (b) { return window.AdminAPI.voidOrder(b.order_id, { write_off: true }); } },
        receipt: { manual: true, run: function (b) { window.open("/receipt.html?order=" + encodeURIComponent(b.order_id), "_blank"); } },
      },
    });
  }

  // The admin CLASS record — the SAME widget as a booking event, fed by enrolment_story.
  function renderClassEvent(id) {
    var host = el("div", {});
    set(host);
    window.Widgets.TransactionDetail.mount(host, {
      role: "admin",
      scope: { id: id },
      fields: { showCoach: true, showNotes: true },
      data: { get: function (i) { return window.TFAuth.apiJSON("/api/admin/classes/" + encodeURIComponent(i)).then(function (r) { return r.booking; }); } },
      onNavigate: function (t) { if (t.kind === "person") go("#/person/" + t.id); },
      actions: {
        cancel: { tone: "danger", back: true, confirm: "Cancel this enrolment and free the seat?", done: "Cancelled.", run: function (b) { return window.API.cancelEnrolment(b.class_session_id, b.player_user_id ? { user_id: b.player_user_id } : {}); } },
        desk_pay: { manual: true, run: function (b) { deskPayModal(b.charge.order_id, b.charge, function () { renderClassEvent(id); }); } },
        refund: { manual: true, run: function (b) { refundModal(b.charge.order_id, b.charge, function () { renderClassEvent(id); }); } },
        unreceipt: unreceiptAction(function (b) { return b.charge.order_id; }),
        void: { confirm: "Void this charge (a mistake)? It drops off the client's statement.", done: "Voided.", run: function (b) { return window.AdminAPI.voidOrder(b.charge.order_id, { write_off: false }); } },
        write_off: { tone: "danger", confirm: "Write off (forgive) this charge?", done: "Written off.", run: function (b) { return window.AdminAPI.voidOrder(b.charge.order_id, { write_off: true }); } },
        receipt: { manual: true, run: function (b) { window.open("/receipt.html?order=" + encodeURIComponent(b.charge.order_id), "_blank"); } },
      },
    });
  }

  // ---- event-story modals + helpers ----------------------------------------
  var modal = function (t) { return UI.modal(t, { lg: true }); };   // shared (Wave 1)
  var toLocal = window.UI.toLocal, addToCalendar = window.UI.addToCalendar;
  // Reused by Propose + Reschedule — pick a datetime + duration, POST via `send`.
  function timeModal(title, b, send, okMsg, then) {
    var m = modal(title);
    var s = el("input", { class: "cf-input", type: "datetime-local", value: toLocal(b.starts_at) });
    var dur = el("select", { class: "cf-input" }, [30, 45, 60, 90, 120].map(function (d) { return el("option", { value: String(d), text: d + " min" }); })); dur.value = String(b.duration_minutes || 60);
    m.body.appendChild(el("div", { class: "cf-field" }, [el("label", { text: "Time" }), s]));
    m.body.appendChild(el("div", { class: "cf-field" }, [el("label", { text: "Duration" }), dur]));
    m.body.appendChild(el("div", { class: "cf-row", style: "justify-content:flex-end;gap:8px;margin-top:10px" }, [
      el("button", { class: "cf-btn", text: "Close", onclick: m.close }),
      el("button", { class: "cf-btn cf-btn-primary", text: "Save", onclick: function () { if (!s.value) { UI.toast("Pick a time.", "warn"); return; } var st = new Date(s.value), en = new Date(st.getTime() + parseInt(dur.value, 10) * 60000); send({ starts_at: st.toISOString(), ends_at: en.toISOString() }).then(function () { UI.toast(okMsg, "info"); m.close(); (then || route)(); }, function (e) { UI.toast(UI.errMsg(e), "error"); }); } }),
    ]));
  }
  // Issue ONE consolidated invoice for a client's current outstanding balance (intra-month).
  // On success, show the number + offer the PDF; on 422 explain why nothing was issued.
  function issueStatementInvoice(clientId) {
    window.AdminAPI.statementInvoice(clientId, {}).then(function (res) {
      var im = modal("Invoice " + (res.invoice_number || ""));
      im.body.appendChild(el("p", { class: "cf-muted", style: "margin:0 0 12px", text:
        "Invoiced the outstanding balance" + (res.emailed ? " and emailed it to the client." : " (no email on file).") +
        " They can pay online or by EFT using the banking details on the invoice." }));
      im.body.appendChild(el("div", { class: "cf-row", style: "justify-content:flex-end;gap:8px" }, [
        res.invoice_id ? el("button", { class: "cf-btn", text: "View invoice PDF", onclick: function () { UI.openAuthedFile("/api/billing/invoice/" + res.invoice_id + "/pdf", (res.invoice_number || "invoice") + ".pdf"); } }) : el("span"),
        el("button", { class: "cf-btn cf-btn-primary", text: "Done", onclick: function () { im.close(); renderPerson(clientId); } }),
      ]));
    }, function (e) {
      var code = e && e.body && e.body.error;
      UI.toast(code === "NOTHING_OWED" ? "Nothing outstanding to invoice."
        : code === "ALL_ALREADY_INVOICED" ? "Everything outstanding is already on an active invoice."
        : UI.errMsg(e), "warn");
    });
  }

  // Money → Invoices — THE RECEIPTING QUEUE. An EFT lands on the bank statement quoting an invoice
  // number and nothing else; this is where the owner gets from that number to the person and records
  // the payment. It adds no capability of its own: the row is CRMUI.invoiceRow and the actions are
  // invoiceActions — the same two the client record uses — over the club-wide invoice list.
  var INVOICES_VIEW = { q: "", status: "unpaid", sort: "number", coach: "" };
  async function moneyInvoices() {
    loading();
    var v = INVOICES_VIEW, list = null;
    try { list = (await window.AdminAPI.invoices({ q: v.q, status: v.status })).invoices || []; } catch (e) {}
    var wrap = el("div", {}, [backBar("Money", "#/money"),
      el("h1", { style: "margin:0 0 4px", text: "Invoices & receipting" }),
      el("p", { class: "cf-muted", style: "margin:0 0 12px;font-size:.88rem",
        text: "Search the invoice number off your bank statement, or a client's name. Mark paid records the payment and emails the receipt." })]);

    var search = el("input", { class: "cf-input", placeholder: "Invoice number or client name…", value: v.q });
    var tmr;
    search.addEventListener("input", function () {
      clearTimeout(tmr);
      tmr = setTimeout(function () { v.q = search.value.trim(); v.typing = true; moneyInvoices(); }, 350);
    });
    function pick(key, opts) {
      var sel = el("select", { class: "cf-input", style: "max-width:190px", onchange: function (ev) { v[key] = ev.target.value; moneyInvoices(); } });
      opts.forEach(function (o) { sel.appendChild(el("option", { value: o[0], text: o[1], selected: v[key] === o[0] ? "selected" : null })); });
      return sel;
    }
    // Coach filter — built from the coaches actually ON these invoices, applied to the loaded list.
    var coachNames = {};
    (list || []).forEach(function (iv) { (iv.coaches || []).forEach(function (n) { coachNames[n] = 1; }); });
    if (v.coach && !coachNames[v.coach]) coachNames[v.coach] = 1;   // keep the choice while it matches nothing
    var coachOpts = [["", "All coaches"]].concat(Object.keys(coachNames).sort().map(function (n) { return [n, n]; }));
    if (list && v.coach) list = list.filter(function (iv) { return (iv.coaches || []).indexOf(v.coach) >= 0; });
    wrap.appendChild(el("div", { class: "cf-row", style: "gap:8px;flex-wrap:wrap;margin-bottom:10px" }, [
      el("div", { style: "flex:1;min-width:200px" }, [search]),
      pick("coach", coachOpts),
      pick("status", [["unpaid", "Unpaid only"], ["all", "All invoices"]]),
      pick("sort", [["number", "Sort: invoice number"], ["client", "Sort: client name"], ["newest", "Sort: newest first"]]),
    ]));

    // A FAILED read must never render as "nothing owed" — that is a false all-clear on money.
    if (list === null) {
      wrap.appendChild(card([el("div", { class: "cf-empty", text: "Couldn't load invoices. Reload to try again." })]));
      set(wrap); return;
    }
    if (v.sort === "number") list.sort(function (a, b) { return String(a.number || "").localeCompare(String(b.number || ""), undefined, { numeric: true }); });
    else if (v.sort === "client") list.sort(function (a, b) { return String(a.client_name || "").localeCompare(String(b.client_name || "")) || String(a.number || "").localeCompare(String(b.number || ""), undefined, { numeric: true }); });

    var owed = list.reduce(function (t, iv) { return t + (iv.doc_status === "void" ? 0 : (iv.outstanding_minor || 0)); }, 0);
    wrap.appendChild(el("div", { class: "cf-muted", style: "margin:0 2px 8px;font-size:.86rem",
      text: list.length + " invoice" + (list.length === 1 ? "" : "s") + " · " + money(owed, clubCur()) + " outstanding" + coachShare() }));
    // An invoice is the client's whole month, so a coach's filter also shows court hire and club
    // charges on the same invoices. Say how much is actually the coach's, or the total reads as his.
    function coachShare() {
      if (!v.coach || list.some(function (iv) { return !iv.outstanding_by_coach; })) return "";
      var his = list.reduce(function (t, iv) {
        return t + (iv.doc_status === "void" ? 0 : ((iv.outstanding_by_coach || {})[v.coach] || 0)); }, 0);
      return his === owed ? "" : " · " + money(his, clubCur()) + " of it is " + v.coach
        + "'s — the rest is other charges on the same invoices";
    }

    var acts = invoiceActions(function () { moneyInvoices(); });
    // Confirm -> run -> say what happened -> reload. (Mark paid is `manual`: it opens its own modal.)
    function actBtn(key, iv, o) {
      var a = acts[key]; if (!a) return null;
      var tone = a.tone || (o && o.tone) || "";
      return el("button", { type: "button", text: a.label || (o && o.label) || key,
        class: "cf-btn cf-btn-sm" + (tone === "ghost" ? " cf-btn-ghost" : (tone ? " cf-btn-" + tone : "")),
        onclick: function () {
          if (a.confirm && !window.confirm(typeof a.confirm === "function" ? a.confirm(iv) : a.confirm)) return;
          if (a.manual) return a.run(iv);
          Promise.resolve(a.run(iv)).then(function (res) {
            UI.toast((typeof a.done === "function" ? a.done(iv, res) : a.done) || "Done.", "info"); moneyInvoices();
          }, function (e) { UI.toast(UI.errMsg(e), "error"); });
        } });
    }
    var c = card([]), l = el("div", { class: "cf-list" });
    if (!list.length) l.appendChild(el("div", { class: "cf-empty", text: v.q ? "No invoice matches that." : (v.status === "unpaid" ? "No unpaid invoices." : "No invoices yet.") }));
    list.forEach(function (iv) {
      l.appendChild(window.CRMUI.invoiceRow(iv, { currency: clubCur(), actBtn: actBtn, showClient: true,
        onClient: function (x) { if (x.user_id) go("#/person/" + x.user_id); } }));
    });
    c.appendChild(l); wrap.appendChild(c);
    set(wrap);
    // The list re-renders as you type — hand the cursor back so a search isn't one letter at a time.
    if (v.typing) { v.typing = false; search.focus(); search.setSelectionRange(search.value.length, search.value.length); }
  }

  // THE invoice actions — mark paid / void / void-keeping-charges — defined ONCE and used by the
  // client record AND Money → Invoices. `refresh` re-renders whichever screen ran the action.
  function invoiceActions(refresh) {
    return {
      invoice_mark_paid: { manual: true, run: function (iv) { invoiceMarkPaidModal(iv, refresh); } },
    // VOIDING AN INVOICE CANCELS THE DOCUMENT, NOT THE DEBT. An invoice renders over live
    // orders and is never a second debt store, so tearing up the printout leaves every charge
    // owed. That is correct and deliberate — but "Void" reads as "cancel this bill", and an
    // owner voided one, saw the balance unchanged, and reasonably filed it as a bug. So the
    // button says "Void document", the prompt leads with the money that will STILL be owed,
    // and the toast repeats it rather than saying a cheerful "Invoice voided."
    // VOID MEANS CANCEL. The document AND the charges under it — one word, one meaning, which
    // is what an owner expects and what he asked for after voiding an invoice and finding the
    // balance unchanged. invoice_void_keep_charges is the escape hatch for the one case that
    // would otherwise lose money: voiding a document you intend to RE-ISSUE (wrong bill-to,
    // wrong period, a missing line). Nothing un-voids an order, so cascading there would
    // destroy the debt for good.
    invoice_void: {
      tone: "danger", label: "Void",
      confirm: function (iv) {
        var owed = money(iv.outstanding_minor || 0, iv.currency || clubCur());
        return "Void invoice " + (iv.number || "") + "?\n\n"
          + "This cancels the invoice AND the " + owed + " of charges on it. Anything already "
          + "PAID is left alone.\n\nThis cannot be undone — there is no un-void. If you "
          + "mean to correct and RE-ISSUE it, use “Void, keep charges” instead.";
      },
      done: function (iv, res) {
        var n = (res && res.charges_voided) || 0;
        return n ? ("Invoice voided — " + n + " charge(s) cancelled, "
                    + money((res && res.amount_minor) || 0, iv.currency || clubCur()) + ".")
                 : "Invoice voided.";
      },
      run: function (iv) { return window.API.invoiceVoid(iv.invoice_id); },
    },
    invoice_void_keep_charges: {
      tone: "ghost", label: "Void, keep charges",
      confirm: function (iv) {
        var owed = money(iv.outstanding_minor || 0, iv.currency || clubCur());
        return "Void the DOCUMENT " + (iv.number || "") + ", keeping the debt?\n\n"
          + owed + " of charges STAY OWED and can be re-invoiced. Use this when you mean to "
          + "correct and re-issue.";
      },
      done: function (iv) {
        var owed = money(iv.outstanding_minor || 0, iv.currency || clubCur());
        return "Document voided — " + owed + " of charges are still owed and billable.";
      },
      run: function (iv) { return window.API.invoiceVoid(iv.invoice_id, { keep_charges: true }); },
    },
    };
  }

  // Mark a whole INVOICE paid by EFT/cash/card-at-desk (settles all its open orders → receipts fire).
  function invoiceMarkPaidModal(iv, then) {
    var cur = iv.currency || clubCur();
    var due = iv.outstanding_minor || iv.total_minor || 0;
    var m = modal("Mark invoice paid");
    m.body.appendChild(el("p", { class: "cf-muted", style: "margin:0 0 10px", text:
      "Invoice " + (iv.number || "") + (iv.client_name ? " — " + iv.client_name : "") + ". "
      + money(due, cur) + " is outstanding. Recording the payment sends the client ONE receipt." }));
    var prov = el("select", { class: "cf-input" }, [["eft", "EFT"], ["cash", "Cash"], ["card_at_desk", "Card at desk"]].map(function (o) { return el("option", { value: o[0], text: o[1] }); }));
    // The amount that actually ARRIVED. Left at the full balance it settles the invoice; a smaller
    // amount settles whole lines, oldest first, and leaves the rest owed (the server's rule).
    var amt = el("input", { class: "cf-input", inputmode: "decimal", value: (due / 100).toFixed(2) });
    var ref = el("input", { class: "cf-input", placeholder: "e.g. EFT / bank reference (optional)" });
    m.body.appendChild(el("div", { class: "cf-field" }, [el("label", { text: "Method" }), prov]));
    m.body.appendChild(el("div", { class: "cf-field" }, [el("label", { text: "Amount received" }), amt]));
    m.body.appendChild(el("div", { class: "cf-field" }, [el("label", { text: "Reference" }), ref]));
    m.body.appendChild(el("div", { class: "cf-row", style: "justify-content:flex-end;gap:8px;margin-top:10px" }, [
      el("button", { class: "cf-btn", text: "Close", onclick: m.close }),
      el("button", { class: "cf-btn cf-btn-primary", text: "Mark paid", onclick: function () {
        var got = Math.round(parseFloat(String(amt.value).replace(",", ".")) * 100);
        if (!(got > 0)) { UI.toast("Enter the amount received.", "warn"); return; }
        var body = { provider: prov.value, reference: (ref.value.trim() || null) };
        if (got < due) body.amount_minor = got;      // a part payment; the full amount sends nothing
        window.API.invoiceMarkPaid(iv.invoice_id, body).then(function (res) {
          // Say what the money DID — a part payment that settled nothing must not read as "paid".
          var msg = "Invoice marked paid.";
          if (res && !res.fully_paid) {
            msg = res.settled
              ? (money(res.collected_minor, cur) + " recorded — " + money(res.outstanding_minor, cur) + " still owed.")
              : "Nothing recorded — that amount doesn't cover the oldest line on this invoice.";
            if (res.settled && res.unallocated_minor) msg += " " + money(res.unallocated_minor, cur) + " could not be placed.";
          }
          UI.toast(msg, (res && !res.fully_paid && !res.settled) ? "warn" : "info");
          m.close(); (then || route)();
        }, function (e) { UI.toast(UI.errMsg(e), "error"); });
      } }),
    ]));
  }

  // UN-RECEIPT — undo a desk payment recorded in error. Defined ONCE and handed to every
  // TransactionDetail mount: the widget is shared, but its ACTIONS map was forked three ways (event,
  // purchase, class), so an action added to one screen silently missed the other two. `orderOf`
  // exists only because those three payloads carry the order id in different places.
  //
  // The confirm says what this is NOT, because "Un-receipt" beside "Refund" invites the assumption
  // that money moves. It does not: the charge simply becomes owed again.
  function unreceiptAction(orderOf) {
    return {
      tone: "danger",
      confirm: function () {
        return "Un-receipt this charge?\n\n"
          + "This undoes a payment recorded in error: no money moves and no refund is issued "
          + "— the charge simply becomes OWED again, and the coach's commission on it is "
          + "reversed.\n\nIf money really did go back to the client, use Refund instead.";
      },
      done: "Un-receipted — the charge is owed again.",
      run: function (b) {
        return window.API.unreceiptOrder(orderOf(b), { reason: "recorded in error" });
      },
    };
  }

  function deskPayModal(orderId, ch, then) {
    var m = modal("Mark as paid");
    var amt = el("input", { class: "cf-input", type: "number", step: "0.01", value: ((ch.amount_minor || 0) / 100).toFixed(2) });
    var prov = el("select", { class: "cf-input" }, [["cash", "Cash"], ["card_at_desk", "Card at desk"], ["eft", "EFT"]].map(function (o) { return el("option", { value: o[0], text: o[1] }); }));
    var ref = el("input", { class: "cf-input", placeholder: "e.g. EFT / bank reference (optional)" });
    m.body.appendChild(el("div", { class: "cf-field" }, [el("label", { text: "Amount" }), amt]));
    m.body.appendChild(el("div", { class: "cf-field" }, [el("label", { text: "Method" }), prov]));
    m.body.appendChild(el("div", { class: "cf-field" }, [el("label", { text: "Reference" }), ref]));
    m.body.appendChild(el("div", { class: "cf-row", style: "justify-content:flex-end;gap:8px;margin-top:10px" }, [
      el("button", { class: "cf-btn", text: "Close", onclick: m.close }),
      el("button", { class: "cf-btn cf-btn-primary", text: "Record payment", onclick: function () { var f = parseFloat(amt.value); if (isNaN(f) || f < 0) { UI.toast("Enter a valid amount.", "warn"); return; } window.API.deskPayment({ order_id: orderId, amount_minor: Math.round(f * 100), provider: prov.value, provider_payment_id: (ref.value.trim() || null) }).then(function () { UI.toast("Payment recorded.", "info"); m.close(); (then || route)(); }, function (e) { UI.toast(UI.errMsg(e), "error"); }); } }),
    ]));
  }
  // THE refund modal — one dialog for both ways a refund starts: the Refund action on a transaction
  // record, and Approve & refund on a member's request. Neither used to offer an AMOUNT, so a partial
  // refund was impossible from the UI even though Yoco, the client, the route and
  // approve_refund_request all supported one the whole way down. Approving also ran on
  // window.prompt/confirm, which can't show a figure or validate it.
  //   opts.request → the approve path: prefills the member's asked-for amount and sends a note.
  function refundModal(orderId, ch, then, opts) {
    opts = opts || {};
    var rq = opts.request || null;
    var cur = ch.currency || clubCur();
    // What is actually still refundable: what was collected, less anything already sent back.
    var paid = (ch.paid_minor != null ? ch.paid_minor : (ch.amount_minor || 0));
    var already = ch.refunded_minor || 0;
    var maxRefund = Math.max(0, paid - already);
    var def = (rq && rq.amount_minor) ? Math.min(rq.amount_minor, maxRefund) : maxRefund;

    var m = modal(rq ? "Approve & refund" : "Refund");
    if (rq) {
      m.body.appendChild(el("p", { class: "cf-muted", style: "margin:0 0 10px;font-size:.9rem", text:
        (rq.requester_name || "The member") + " asked for " + money(rq.amount_minor, cur) + " back"
        + (rq.reason ? " — “" + rq.reason + "”" : "") + "." }));
    }
    m.body.appendChild(el("p", { class: "cf-muted", style: "margin:0 0 10px;font-size:.9rem", text:
      money(maxRefund, cur) + " is available to refund via Yoco"
      + (already ? " (" + money(already, cur) + " already returned)" : "") + "." }));

    var amtI = el("input", { class: "cf-input", type: "number", step: "0.01", min: "0.01",
                             max: String(maxRefund / 100), value: (def / 100).toFixed(2),
                             style: "max-width:160px" });
    m.body.appendChild(el("div", { class: "cf-field" }, [
      el("label", { text: "Amount to refund (" + cur + ")" }), amtI,
      el("div", { class: "cf-muted", style: "font-size:.8rem", text:
        "Refund less than the full amount to return only part of it." }),
    ]));

    var noteI = null;
    if (rq) {
      noteI = el("input", { class: "cf-input", placeholder: "Optional note (kept on the record)" });
      m.body.appendChild(el("div", { class: "cf-field" }, [el("label", { text: "Note" }), noteI]));
    }
    var cancel = el("input", { type: "checkbox" }); cancel.style.width = "auto";
    m.body.appendChild(el("label", { class: "cf-row", style: "gap:8px;align-items:center" },
      [cancel, el("span", { text: "Also cancel the booking + free the slot" })]));

    var go = el("button", { class: "cf-btn cf-btn-primary", text: rq ? "Approve & refund" : "Refund" });
    go.addEventListener("click", async function () {
      var amt = Math.round(parseFloat(amtI.value || "0") * 100);
      if (!(amt > 0)) { UI.toast("Enter an amount to refund.", "warn"); return; }
      if (amt > maxRefund) { UI.toast("That's more than is available to refund.", "warn"); return; }
      // A FULL refund must send NO amount — that is the form Yoco accepts reliably, and an explicit
      // figure equal to the total has been refused before. Only a genuine PARTIAL carries an amount.
      var body = { cancel_booking: cancel.checked };
      if (amt < maxRefund) body.amount_minor = amt;
      go.disabled = true;
      try {
        if (rq) {
          body.note = (noteI && noteI.value.trim()) || null;
          await window.AdminAPI.approveRefundRequest(rq.id, body);
        } else {
          body.order_id = orderId;
          await window.AdminAPI.yocoRefund(body);
        }
        UI.toast(amt < maxRefund ? "Refunded " + money(amt, cur) + "." : "Refunded.", "info");
        m.close(); (then || route)();
      } catch (e) { go.disabled = false; UI.toast(UI.errMsg(e), "error"); }
    });
    m.body.appendChild(el("div", { class: "cf-row", style: "justify-content:flex-end;gap:8px;margin-top:12px" }, [
      el("button", { class: "cf-btn", text: "Close", onclick: m.close }), go,
    ]));
  }
  async function reassignModal(b, then) {
    var m = modal("Reassign coach");
    var sel = el("select", { class: "cf-input" }, [el("option", { value: "", text: "Loading coaches…" })]);
    m.body.appendChild(el("div", { class: "cf-field" }, [el("label", { text: "New coach" }), sel]));
    var footer = el("div", { class: "cf-row", style: "justify-content:flex-end;gap:8px;margin-top:10px" }, [el("button", { class: "cf-btn", text: "Close", onclick: m.close })]);
    m.body.appendChild(footer);
    try {
      var coaches = ((await window.AdminAPI.coaches()).coaches || []).filter(function (c) { return String(c.user_id) !== String((b.coach || {}).user_id) && c.is_bookable !== false; });
      UI.clear(sel);
      if (!coaches.length) { sel.appendChild(el("option", { value: "", text: "No other bookable coaches" })); return; }
      sel.appendChild(el("option", { value: "", text: "Choose a coach…" }));
      coaches.forEach(function (c) { sel.appendChild(el("option", { value: c.user_id, text: c.display_name || [c.first_name, c.surname].filter(Boolean).join(" ") || c.email })); });
      footer.appendChild(el("button", { class: "cf-btn cf-btn-primary", text: "Reassign", onclick: function () { if (!sel.value) { UI.toast("Pick a coach.", "warn"); return; } window.AdminAPI.reassignCoach(b.id, { coach_user_id: sel.value }).then(function () { UI.toast("Reassigned.", "info"); m.close(); (then || route)(); }, function (e) { UI.toast(UI.errMsg(e), "error"); }); } }));
    } catch (e) { UI.clear(sel); sel.appendChild(el("option", { value: "", text: UI.errMsg(e) })); }
  }
  // ---- SETUP (config brought into the SPA — reuses the AdminUI editor library) --------------
  // Setup — the shared Widgets.Setup shell (gold standard) over the owner's sections. Services use the
  // shared Widgets.ServiceList (all services + edit + lifecycle). FRONTEND-STANDARDISATION Wave 6.
  var ADMIN_SETUP = [
    { key: "profile", label: "Club profile & payments", desc: "Name, contact, branding, accepted payment methods",
      mount: function (h) { window.AdminAPI.onboarding().then(function (d) { UI.clear(h); window.AdminUI.clubProfile(h, d || {}, { saveLabel: "Save changes" }); setupPayments(h, (d && d.policy) || {}); }, function (e) { UI.clear(h); h.appendChild(el("div", { class: "cf-empty", text: UI.errMsg(e) })); }); } },
    { key: "billing-details", label: "Company & billing details", desc: "Legal name, VAT/reg no., bank details & terms for invoices",
      mount: function (h) { UI.clear(h); window.AdminUI.billingDetails(h); } },
    { key: "courts", label: "Courts & hours", desc: "Courts, surfaces and weekly playing hours",
      mount: function (h) { UI.clear(h); window.AdminUI.courtsManage(h); } },
    { key: "services", label: "Services & pricing", desc: "Lessons, classes, court hire — prices, packages, commission",
      mount: function (h) { window.Widgets.ServiceList.mount(h, { role: "admin", kinds: ["lesson", "class", "court"], allowCreate: true, onCreate: adminNewService }); } },
    { key: "memberships", label: "Memberships", desc: "Membership tiers, limits, access hours & the signup trial",
      mount: function (h) { UI.clear(h); window.AdminUI.membershipServices(h); } },
    { key: "equipment", label: "Equipment hire", desc: "Ball machine, racquets, balls — flat-fee booking add-ons",
      mount: function (h) { UI.clear(h); window.AdminUI.equipmentManage(h); } },
    // (Session packs are no longer a standalone section — a pack belongs to ONE specific service and
    //  is created/edited under it in Services & pricing. See docs/specs/FRONTEND-STANDARDISATION.md.)
    { key: "coaches", label: "Coaches & commission", desc: "Invite, hide or remove coaches · rent + commission",
      mount: function (h) { UI.clear(h); window.AdminUI.coachManage(h); } },
    { key: "promotions", label: "Promotions & offers", desc: "Run a special with a promo code — e.g. 20% off memberships",
      mount: function (h) { UI.clear(h); window.AdminUI.promotions(h); } },
    // Find a Game + the seat rule. The ONLY place the two switches can be flipped — before this
    // screen existed they were SQL-only, which is exactly how the entitlement caps ended up
    // shipped-but-inert for weeks (docs/specs/COMMUNITY-ENGINE.md).
    { key: "community", label: "Community & games", desc: "Find a Game, guest fees, invitations & player levels",
      mount: function (h) { UI.clear(h); window.AdminUI.communityManage(h); } },
    { key: "games", label: "Games & invitations", desc: "Who's playing, what's unpaid, who's been invited",
      mount: function (h) { UI.clear(h); window.AdminUI.communityGames(h); } },
  ];
  // Owner creates a court SERVICE (a club-owned court-hire tier, e.g. Hardcourt vs Clay). Each is a
  // billing.product(kind=court_booking) with its own price; courts are then ALLOCATED to it under
  // Setup → Courts & hours. More durations / packs are added by opening it in the services list.
  async function newCourtService() {
    var m = modal("New court service");
    var name = el("input", { class: "cf-input", placeholder: "e.g. Clay court hire" });
    var dur = el("select", { class: "cf-input" }, [30, 60, 90, 120].map(function (d) { return el("option", { value: String(d), text: d + " min" }); })); dur.value = "60";
    var price = el("input", { class: "cf-input", type: "number", placeholder: "Price e.g. 280" });
    m.body.appendChild(el("p", { class: "cf-muted", style: "margin:0 0 8px;font-size:.85rem", text: "A court-hire tier with its own price. After creating it, allocate courts to it in Courts & hours, and add more durations or packs by opening it in the services list." }));
    m.body.appendChild(el("div", { class: "cf-field" }, [el("label", { text: "Name" }), name]));
    m.body.appendChild(el("div", { class: "cf-field" }, [el("label", { text: "Duration" }), dur]));
    m.body.appendChild(el("div", { class: "cf-field" }, [el("label", { text: "Price (per booking)" }), price]));
    var footer = el("div", { class: "cf-row", style: "justify-content:flex-end;gap:8px;margin-top:10px" }, [el("button", { class: "cf-btn", text: "Close", onclick: m.close })]);
    footer.appendChild(el("button", { class: "cf-btn cf-btn-primary", text: "Create", onclick: async function () {
      var nm = name.value.trim(); if (!nm) { UI.toast("Name the court service.", "warn"); return; }
      var amt = Math.round(parseFloat(price.value) * 100);
      if (isNaN(amt) || amt < 0) { UI.toast("Enter a price.", "warn"); return; }
      try {
        await window.AdminAPI.createProduct({ kind: "court_booking", name: nm, description: "",
          prices: [{ audience: "any", amount_minor: amt, unit: "per_booking", duration_minutes: parseInt(dur.value, 10) || 60 }] });
        UI.toast("Court service created — allocate courts to it in Courts & hours.", "info"); m.close(); renderSetup("services");
      } catch (e) { UI.toast(UI.errMsg(e), "error"); }
    } }));
    m.body.appendChild(footer);
  }
  // Owner creates a service. Lessons are created PER COACH (pick the coach); classes have their own
  // home; courts create a court SERVICE (tier). Delegates to POST /api/services or /products.
  async function adminNewService(kind) {
    if (kind === "class") { UI.toast("Create classes under Diary → Classes.", "info"); return; }
    if (kind === "court") { newCourtService(); return; }
    var m = modal("New lesson");
    var sel = el("select", { class: "cf-input" }, [el("option", { value: "", text: "Loading coaches…" })]);
    var name = el("input", { class: "cf-input", placeholder: "e.g. Private lesson" });
    var dur = el("select", { class: "cf-input" }, [30, 45, 60, 90, 120].map(function (d) { return el("option", { value: String(d), text: d + " min" }); })); dur.value = "60";
    var price = el("input", { class: "cf-input", type: "number", placeholder: "Price e.g. 400" });
    m.body.appendChild(el("div", { class: "cf-field" }, [el("label", { text: "Coach" }), sel]));
    m.body.appendChild(el("div", { class: "cf-field" }, [el("label", { text: "Name" }), name]));
    m.body.appendChild(el("div", { class: "cf-field" }, [el("label", { text: "Duration" }), dur]));
    m.body.appendChild(el("div", { class: "cf-field" }, [el("label", { text: "Price (per session)" }), price]));
    var footer = el("div", { class: "cf-row", style: "justify-content:flex-end;gap:8px;margin-top:10px" }, [el("button", { class: "cf-btn", text: "Close", onclick: m.close })]);
    m.body.appendChild(footer);
    try {
      var coaches = (await window.AdminAPI.coaches()).coaches || [];
      UI.clear(sel);
      if (!coaches.length) { sel.appendChild(el("option", { value: "", text: "No coaches — invite one first" })); return; }
      sel.appendChild(el("option", { value: "", text: "Choose a coach…" }));
      coaches.forEach(function (c) { sel.appendChild(el("option", { value: c.user_id || c.id, text: c.display_name || [c.first_name, c.surname].filter(Boolean).join(" ") || c.email })); });
      footer.appendChild(el("button", { class: "cf-btn cf-btn-primary", text: "Create", onclick: function () {
        var pr = parseFloat(price.value);
        if (!sel.value) { UI.toast("Pick a coach.", "warn"); return; }
        if (!name.value.trim() || isNaN(pr) || pr < 0) { UI.toast("Add a name and price.", "warn"); return; }
        window.AdminAPI.createService({ service_kind: "lesson", coach_user_id: sel.value, name: name.value.trim(), duration_minutes: parseInt(dur.value, 10), amount_minor: Math.round(pr * 100) })
          .then(function () { UI.toast("Lesson created — tap it to add durations, packages or commission.", "info"); m.close(); renderSetup("services"); }, function (e) { UI.toast(UI.errMsg(e), "error"); });
      } }));
    } catch (e) { UI.clear(sel); sel.appendChild(el("option", { value: "", text: UI.errMsg(e) })); }
  }
  function renderSetup(section) {
    var host = el("div", {});
    set(host);
    window.Widgets.Setup.mount(host, {
      active: section, sections: ADMIN_SETUP, backHash: "#/setup",
      onOpen: function (k) { go("#/setup/" + k); },
      title: "Setup", intro: "Configure your club. Changes save per section.",
    });
  }
  function setupPayments(host, policy) {
    var c = el("div", { class: "cf-card" }, [
      el("h3", { text: "Payment methods" }),
      el("p", { class: "cf-muted", text: "Which ways the club accepts payment. Each service can then choose which of these it offers." }),
    ]);
    function flag(key, label, hint) {
      var lbl = el("label", { class: "cf-row", style: "cursor:pointer;gap:10px;align-items:flex-start;margin-top:8px" });
      var cb = el("input", { type: "checkbox" }); cb.checked = !!policy[key]; cb.style.width = "auto";
      cb.addEventListener("change", async function () {
        cb.disabled = true; var body = {}; body[key] = cb.checked;
        try { await window.AdminAPI.patchPolicy(body); policy[key] = cb.checked; UI.toast("Saved.", "info"); }
        catch (e) { cb.checked = !cb.checked; UI.toast(UI.errMsg(e), "error"); }
        finally { cb.disabled = false; }
      });
      lbl.appendChild(cb);
      lbl.appendChild(el("div", {}, [el("div", { style: "font-weight:600", text: label }), hint ? el("div", { class: "cf-muted", style: "font-size:.82rem", text: hint }) : null].filter(Boolean)));
      return lbl;
    }
    c.appendChild(flag("allow_online_payment", "Pay online (card)", "Yoco — card + Apple/Google/Samsung Pay."));
    c.appendChild(flag("allow_pay_at_court", "Pay at the club", "Settle at the front desk."));
    c.appendChild(flag("allow_monthly_account", "Monthly account", "Charges accrue on a tab, invoiced monthly."));
    host.appendChild(c);
    host.appendChild(marketingConsentCard(policy));
    host.appendChild(peakHoursCard(policy));
    host.appendChild(membershipLimitsCard(policy));
  }

  // Whether a NEW member starts opted IN to marketing. This was SQL-only until now, which is the
  // same mistake the entitlement caps and the seat rule both made: a switch nobody can reach is a
  // switch nobody turns on. It matters more than it looks — nothing on the signup form ever set
  // marketing_opt_in and the column defaults false, so every self-signup landed opted-OUT having
  // never been asked (368 trials produced ~38 reachable people).
  function marketingConsentCard(policy) {
    var c = el("div", { class: "cf-card" }, [
      el("h3", { text: "Marketing consent" }),
      el("p", { class: "cf-muted", text: "What happens when someone creates an account. Existing members are not changed either way — this only sets the starting position for new signups." }),
    ]);
    var lbl = el("label", { class: "cf-row", style: "cursor:pointer;gap:10px;align-items:flex-start;margin-top:8px" });
    var cb = el("input", { type: "checkbox" }); cb.checked = !!policy.marketing_opt_in_default; cb.style.width = "auto";
    cb.addEventListener("change", async function () {
      cb.disabled = true;
      try {
        await window.AdminAPI.patchPolicy({ marketing_opt_in_default: cb.checked });
        policy.marketing_opt_in_default = cb.checked;
        UI.toast("Saved.", "info");
      } catch (e) { cb.checked = !cb.checked; UI.toast(UI.errMsg(e), "error"); }
      finally { cb.disabled = false; }
    });
    lbl.appendChild(cb);
    lbl.appendChild(el("div", {}, [
      el("div", { style: "font-weight:600", text: "New members start opted in to club emails" }),
      el("div", { class: "cf-muted", style: "font-size:.82rem", text: "They can unsubscribe at any time. Leave this off to require an explicit opt-in instead." }),
    ]));
    c.appendChild(lbl);
    c.appendChild(el("p", { class: "cf-muted", style: "font-size:.8rem;margin-top:10px",
      text: "If you switch this on, POPIA expects two things: the signup screen must say plainly that members will receive club updates and can opt out, and every marketing email must carry an unsubscribe link. Transactional email — bookings, receipts, reminders — is unaffected and always sends." }));
    return c;
  }

  // Club-wide DEFAULT membership entitlement caps. Every membership inherits these — including the
  // 7-day trial, which is why they live on the club and not only on each tier: the trial usually has
  // no price row of its own, so per-tier caps never applied to it and a trialist could book free
  // courts all day. A tier can still set its own limits (Setup → Memberships) to override.
  function membershipLimitsCard(policy) {
    var c = el("div", { class: "cf-card" }, [
      el("h3", { text: "What a membership includes (per day)" }),
      el("p", { class: "cf-muted", text: "Applies to EVERY membership, including the free trial. Anything beyond these limits is simply charged as a normal paid booking — members are never blocked. Leave blank for no limit." }),
    ]);
    function numRow(label, key, placeholder, hint) {
      var i = el("input", { class: "cf-input", type: "number", min: 1, placeholder: placeholder,
                            value: (policy[key] == null ? "" : policy[key]), style: "max-width:120px" });
      c.appendChild(el("div", { class: "cf-field" }, [
        el("label", { text: label }), i,
        el("div", { class: "cf-muted cf-tiny", text: hint }),
      ]));
      return i;
    }
    var perDay = numRow("Free bookings per day", "default_max_covered_per_day", "e.g. 1",
                        "A member's 2nd court on the same day is charged.");
    var minutes = numRow("Longest free booking (minutes)", "default_max_covered_minutes", "e.g. 90",
                         "A longer booking than this is charged in full.");
    var courts = numRow("Different courts per day", "default_max_courts_per_day", "no limit",
                        "Rarely needed — leave blank unless you're capping court spread.");
    var save = el("button", { class: "cf-btn cf-btn-sm cf-btn-primary", text: "Save limits", style: "margin-top:10px" });
    save.addEventListener("click", async function () {
      function val(i) { var v = parseInt(i.value, 10); return (isNaN(v) || v < 1) ? null : v; }
      var body = { default_max_covered_per_day: val(perDay),
                   default_max_covered_minutes: val(minutes),
                   default_max_courts_per_day: val(courts) };
      save.disabled = true;
      try {
        await window.AdminAPI.patchPolicy(body);
        Object.keys(body).forEach(function (k) { policy[k] = body[k]; });
        UI.toast("Limits saved.", "info");
      } catch (e) { UI.toast(UI.errMsg(e), "error"); } finally { save.disabled = false; }
    });
    c.appendChild(save);
    return c;
  }

  // Peak court-hours editor (club-wide). When a court booking STARTS in this window it's charged the PEAK
  // price set per duration (Setup → Services); membership coverage still wins first. Empty = no peak pricing.
  function peakHoursCard(policy) {
    var DOW = [["1", "Mon"], ["2", "Tue"], ["3", "Wed"], ["4", "Thu"], ["5", "Fri"], ["6", "Sat"], ["7", "Sun"]];
    function m2t(m) { if (m == null || m === "") return ""; m = parseInt(m, 10); return ("0" + Math.floor(m / 60)).slice(-2) + ":" + ("0" + (m % 60)).slice(-2); }
    function t2m(s) { if (!s) return null; var p = String(s).split(":"); return (parseInt(p[0], 10) || 0) * 60 + (parseInt(p[1], 10) || 0); }
    var c = el("div", { class: "cf-card" }, [
      el("h3", { text: "Peak court hours" }),
      el("p", { class: "cf-muted", text: "During these hours, court hire is charged the PEAK price you set per duration (Setup → Services → a court). Members covered by their plan stay free. Leave empty for no peak pricing." }),
    ]);
    // N WINDOWS, matching the per-court editor. A club's peak is not one rule — NextPoint's is
    // weekday EVENINGS plus Saturday MORNING — and with a single row an owner had to set every
    // court individually to express it, which is also why a court added LATER silently inherited
    // only half the peak.
    //
    // Seeded from the stored windows; a club still on the legacy single columns is shown that
    // window as its first row, because the resolver falls back to it. The screen has to show what
    // is in force, and saving then moves the club onto rows without the owner noticing a migration.
    var wins = (policy.peak_windows || []).map(function (w) {
      return { days: (w.days != null && w.days !== "") ? String(w.days).split(",").map(function (x) { return x.trim(); }).filter(Boolean) : null,
               start: w.start_min, end: w.end_min };
    });
    if (!wins.length && (policy.peak_start_min != null || policy.peak_end_min != null)) {
      wins = [{ days: (policy.peak_days != null && policy.peak_days !== "") ? String(policy.peak_days).split(",").map(function (x) { return x.trim(); }).filter(Boolean) : null,
                start: policy.peak_start_min, end: policy.peak_end_min }];
    }

    var rowsBox = el("div", { style: "margin-top:8px" });
    function draw() {
      UI.clear(rowsBox);
      wins.forEach(function (w, idx) {
        var sel = {};
        var chips = el("div", { class: "cf-row", style: "gap:4px;flex-wrap:wrap" });
        DOW.forEach(function (o) {
          // null days = EVERY day, so show all chips on rather than blank — a blind re-save of a
          // blank row would otherwise switch the window off.
          var on = w.days ? w.days.indexOf(o[0]) >= 0 : true;
          sel[o[0]] = on;
          // .cf-day.on is a SOLID green pill (white text) — the old cf-chip tint read as unselected.
          var b = el("button", { class: "cf-day" + (on ? " on" : ""), text: o[1], type: "button" });
          b.addEventListener("click", function () {
            sel[o[0]] = !sel[o[0]]; b.className = "cf-day" + (sel[o[0]] ? " on" : "");
            w.days = DOW.filter(function (x) { return sel[x[0]]; }).map(function (x) { return x[0]; });
          });
          chips.appendChild(b);
        });
        var pf = el("input", { type: "time", value: m2t(w.start), style: "max-width:110px" });
        var pt = el("input", { type: "time", value: m2t(w.end), style: "max-width:110px" });
        pf.addEventListener("input", function () { w.start = t2m(pf.value); });
        pt.addEventListener("input", function () { w.end = t2m(pt.value); });
        var rm = el("button", { class: "cf-btn cf-btn-sm cf-btn-ghost", type: "button", text: "Remove" });
        rm.addEventListener("click", function () { wins.splice(idx, 1); draw(); });
        rowsBox.appendChild(el("div", { class: "cf-row", style: "gap:8px;align-items:center;flex-wrap:wrap;margin-top:6px" }, [
          el("span", { class: "cf-muted cf-tiny", text: "Peak on:" }), chips,
          el("span", { class: "cf-muted cf-tiny", text: "from" }), pf,
          el("span", { class: "cf-muted cf-tiny", text: "to" }), pt, rm,
        ]));
      });
      if (!wins.length) {
        rowsBox.appendChild(el("div", { class: "cf-muted cf-tiny", text: "No club-wide peak hours — courts charge the base price unless a court sets its own." }));
      }
    }
    draw();
    c.appendChild(rowsBox);

    var add = el("button", { class: "cf-btn cf-btn-sm", type: "button", style: "margin-top:8px", text: "+ Add peak window" });
    add.addEventListener("click", function () { wins.push({ days: null, start: null, end: null }); draw(); });
    c.appendChild(add);

    var save = el("button", { class: "cf-btn cf-btn-sm cf-btn-primary", text: "Save peak hours", style: "margin-top:10px;margin-left:8px" });
    save.addEventListener("click", async function () {
      var payload = wins
        .filter(function (w) { return w.start != null && w.end != null && w.end > w.start; })
        .map(function (w) {
          return { days: (w.days && w.days.length && w.days.length < 7) ? w.days.map(Number) : null,
                   start_min: w.start, end_min: w.end };
        });
      // The legacy columns are CLEARED on every save so the club can never hold both: the resolver
      // prefers rows and would ignore the columns, and a leftover column is a value that looks live
      // and is not.
      var body = { peak_windows: payload, peak_days: null, peak_start_min: null, peak_end_min: null };
      save.disabled = true;
      try {
        await window.AdminAPI.patchPolicy(body);
        policy.peak_windows = payload.map(function (w) {
          return { days: w.days ? w.days.join(",") : null, start_min: w.start_min, end_min: w.end_min };
        });
        policy.peak_days = null; policy.peak_start_min = null; policy.peak_end_min = null;
        UI.toast(payload.length ? "Peak hours saved." : "Club-wide peak cleared.", "info");
      } catch (e) { UI.toast(UI.errMsg(e), "error"); } finally { save.disabled = false; }
    });
    c.appendChild(save);
    return c;
  }

  // ---- INSIGHTS (Phase-2 court-utilisation heatmap + the Business Overview dashboard) -------
  // ---- OVERVIEW (business insights as a first-class tab) ------------------------------------------
  // Month pager + sub-tabs + daily graphs, all bound to ONE endpoint (GET /api/insights/overview)
  // that RECONCILES with Money → Sales/Bookings by day. Charts go through ONE shared ECharts seam
  // (ovBase/mountChart) — every panel is config, never a forked chart. ECharts is lazy-loaded (the
  // one sanctioned charting dep, already used by /overview.html); the old iframe is retired.
  var OV_MONTH = null, OV_TAB = "traffic", OV_DATA = null, OV_CHARTS = [];
  var OV_TABS = [["traffic", "Traffic"], ["acquisition", "Acquisition"], ["bookings", "Bookings"], ["revenue", "Revenue"], ["members", "Members"], ["experience", "NPS"], ["courts", "Courts"]];
  function ensureECharts() { return window.echarts ? Promise.resolve() : loadScript("https://cdn.jsdelivr.net/npm/echarts@5.5.0/dist/echarts.min.js"); }
  function disposeCharts() { (OV_CHARTS || []).forEach(function (c) { try { window.removeEventListener("resize", c.ro); c.chart.dispose(); } catch (e) {} }); OV_CHARTS = []; }
  function mjr(v) { return (v || 0) / 100; }
  function ovDayLabels(days) { return (days || []).map(function (d) { return parseInt(d.slice(8), 10); }); }
  function ovMoneyShort(v) { return v >= 1000 ? ((v / 1000).toFixed(v % 1000 ? 1 : 0) + "k") : String(Math.round(v)); }
  // The ONE chart-option builder: a day-of-month x-axis + N bar/line series. `opts.money` (a currency)
  // formats the y-axis + tooltip in money (series data is already major units).
  function ovBase(days, series, opts) {
    opts = opts || {}; var fmt = opts.money;
    return {
      color: series.map(function (s) { return s.color; }),
      grid: { left: fmt ? 52 : 38, right: 14, top: 30, bottom: 24 },
      tooltip: { trigger: "axis", valueFormatter: fmt ? function (v) { return money(Math.round(v * 100), fmt); } : undefined },
      legend: { top: 0, itemWidth: 11, itemHeight: 11, textStyle: { fontSize: 11 } },
      xAxis: { type: "category", data: ovDayLabels(days), axisTick: { show: false }, axisLabel: { fontSize: 10, color: "#6b7280" }, axisLine: { lineStyle: { color: "#e5e7eb" } } },
      yAxis: { type: "value", minInterval: fmt ? undefined : 1, splitLine: { lineStyle: { color: "#f0f2ef" } }, axisLabel: { fontSize: 10, color: "#6b7280", formatter: fmt ? ovMoneyShort : undefined } },
      series: series.map(function (s) {
        return {
          name: s.name, type: s.type || "bar", data: s.data, stack: s.stack, smooth: true, symbol: "none",
          barMaxWidth: 20, itemStyle: { borderRadius: s.type === "line" ? 0 : 3 },
          lineStyle: s.type === "line" ? { width: 2 } : undefined, areaStyle: s.area ? { opacity: 0.12 } : undefined,
        };
      }),
    };
  }
  function ovSum(a) { return (a || []).reduce(function (x, y) { return x + (y || 0); }, 0); }
  // Export the month's daily series as CSV (one row per day; flat series + the membership tiers).
  // Money columns are in minor units (cents) — the raw stored value; kept exact for spreadsheets.
  function ovExportCsv(data) {
    var days = data.days || [], s = data.series || {};
    var flatKeys = Object.keys(s).filter(function (k) { return Array.isArray(s[k]); });
    var tiers = (s.tier_series && typeof s.tier_series === "object") ? Object.keys(s.tier_series) : [];
    var header = ["date"].concat(flatKeys).concat(tiers.map(function (t) { return "tier_" + t; }));
    var lines = [header.join(",")];
    days.forEach(function (day, i) {
      var row = [day];
      flatKeys.forEach(function (k) { var v = s[k][i]; row.push(v == null ? 0 : v); });
      tiers.forEach(function (t) { row.push((s.tier_series[t] || [])[i] || 0); });
      lines.push(row.join(","));
    });
    var blob = new Blob([lines.join("\n")], { type: "text/csv;charset=utf-8" });
    var url = URL.createObjectURL(blob);
    var a = el("a", { href: url, download: "overview-" + (data.month || "export") + ".csv" });
    document.body.appendChild(a); a.click(); document.body.removeChild(a);
    setTimeout(function () { URL.revokeObjectURL(url); }, 1000);
  }
  // Stable colours for membership tiers. 'Trial' is ALWAYS amber (so it reads the same in the stacked
  // area + the donut + across months); every other tier draws from the palette in sorted order.
  var OV_TIER_PALETTE = ["#1f7a4d", "#4a7fb5", "#9b6dc4", "#d9694a", "#3fae9c", "#c05780", "#6b8e23", "#b5892f"];
  function ovTierColors(names) {
    var m = {}, j = 0;
    names.forEach(function (n) { m[n] = (n === "Trial") ? "#c79a3e" : OV_TIER_PALETTE[j++ % OV_TIER_PALETTE.length]; });
    return m;
  }
  // ONE donut option-builder (the mix snapshot). pairs = [{name, value, color}].
  function ovPieOption(pairs) {
    return {
      color: pairs.map(function (p) { return p.color; }),
      tooltip: { trigger: "item", formatter: "{b}: {c} ({d}%)" },
      legend: { bottom: 0, itemWidth: 11, itemHeight: 11, textStyle: { fontSize: 11 } },
      series: [{
        type: "pie", radius: ["46%", "70%"], center: ["50%", "44%"], avoidLabelOverlap: true,
        label: { show: false }, labelLine: { show: false },
        data: pairs.map(function (p) { return { name: p.name, value: p.value }; }),
      }],
    };
  }
  function mountChart(container, buildOption) {
    container.style.minHeight = "260px";
    ensureECharts().then(function () {
      try {
        var chart = window.echarts.init(container);
        chart.setOption(buildOption());
        var ro = function () { try { chart.resize(); } catch (e) {} };
        window.addEventListener("resize", ro);
        OV_CHARTS.push({ chart: chart, ro: ro });
      } catch (e) { container.appendChild(el("div", { class: "cf-empty", text: "Chart unavailable." })); }
    }, function () { UI.clear(container); container.appendChild(el("div", { class: "cf-empty", text: "Charts couldn't load — check your connection." })); });
  }
  function ovChartCard(body, title, height) {
    var c = card([window.CRMUI.sectionHead(title)]);
    var cc = el("div", { style: "height:" + (height || 300) + "px" });
    c.appendChild(cc); body.appendChild(c); return cc;
  }
  function ovBreakdown(title, rows) {
    var c = card([window.CRMUI.sectionHead(title)]);
    if (!rows || !rows.length) { c.appendChild(el("div", { class: "cf-empty", text: "No data yet." })); return c; }
    var l = el("div", { class: "cf-list" });
    rows.forEach(function (r) {
      l.appendChild(el("div", { class: "cf-item" }, [
        el("div", { class: "cf-item-main" }, [el("div", { class: "cf-item-t", text: r.label })]),
        el("span", { style: "font-weight:700", text: r.visits }),
      ]));
    });
    c.appendChild(l); return c;
  }

  async function renderOverview() {
    loading();
    try { OV_DATA = await window.AdminAPI.overview(OV_MONTH); }
    catch (e) { set(el("div", {}, [el("h1", { text: "Overview" }), el("div", { class: "cf-empty", text: UI.errMsg(e) })])); return; }
    OV_MONTH = OV_DATA.month;
    paintOverview();
  }
  function paintOverview() {
    disposeCharts();
    var data = OV_DATA, cur = data.currency || clubCur();
    var wrap = el("div", {});
    function shift(n) { OV_MONTH = addMonth(data.month, n); renderOverview(); }
    wrap.appendChild(el("div", { class: "cf-row", style: "justify-content:space-between;align-items:center;margin-bottom:8px" }, [
      el("h1", { style: "margin:0", text: "Overview" }),
      el("div", { class: "cf-row", style: "gap:6px;align-items:center" }, [
        el("button", { class: "cf-btn cf-btn-sm cf-btn-ghost", text: "‹", onclick: function () { shift(-1); } }),
        el("span", { style: "font-weight:600;min-width:104px;text-align:center", text: monthLabel(data.month) }),
        el("button", { class: "cf-btn cf-btn-sm cf-btn-ghost", text: "›", onclick: function () { shift(1); } }),
        el("button", { class: "cf-btn cf-btn-sm cf-btn-ghost", title: "Download this month's daily figures as CSV", text: "⤓ CSV", onclick: function () { ovExportCsv(data); } }),
      ]),
    ]));
    wrap.appendChild(UI.subtabs(OV_TAB, OV_TABS, function (k) { OV_TAB = k; paintOverview(); }));
    var body = el("div", { style: "margin-top:12px" });
    wrap.appendChild(body);
    set(wrap);
    renderOvTab(body, data, cur);
  }
  function renderOvTab(body, data, cur) {
    if (OV_TAB === "bookings") return ovBookings(body, data, cur);
    if (OV_TAB === "revenue") return ovRevenue(body, data, cur);
    if (OV_TAB === "members") return ovMembers(body, data, cur);
    if (OV_TAB === "experience") return ovExperience(body, data, cur);
    if (OV_TAB === "courts") return ovCourts(body);
    if (OV_TAB === "acquisition") return ovAcquisition(body);
    return ovTraffic(body, data, cur);
  }
  function ovTraffic(body, data, cur) {
    var s = data.series, k = data.kpis;
    // HEADLINE = public unique PEOPLE (not-signed-in) vs signed-in people. Public = authed≠true, so a
    // logged-in member's in-app navigation counts as members-area, never as public traffic.
    body.appendChild(card([window.CRMUI.stats([
      { value: k.public_visitors, label: "Public visitors" },
      { value: k.logged_in_visitors, label: "Logged-in visitors" },
      { value: k.unique_visitors, label: "Total unique" },
    ])]));
    // Hero: public unique visitors per day (PEOPLE — the honest top-of-funnel number).
    mountChart(ovChartCard(body, "Public unique visitors per day"), function () {
      return ovBase(data.days, [
        { name: "Public visitors", data: s.public_visitors, color: "#1f7a4d", area: true, type: "line" },
      ]);
    });
    body.appendChild(el("div", { class: "cf-muted", style: "font-size:.78rem;margin:8px 2px 14px", text: "Public = people who are NOT signed in (your marketing-site audience). A logged-in member browsing the app is counted under members-area below, not here — so this is genuine top-of-funnel reach." }));
    // Page views context (clearly labelled as PAGE VIEWS, not people) — public vs in-app.
    mountChart(ovChartCard(body, "Page views per day · public vs signed-in", 240), function () {
      return ovBase(data.days, [
        { name: "Public", data: s.public_visits, color: "#9cc4b0", stack: "pv" },
        { name: "Signed-in (in-app)", data: s.logged_in_visits, color: "#1f7a4d", stack: "pv" },
      ]);
    });
    body.appendChild(el("div", { class: "cf-muted", style: "font-size:.78rem;margin:8px 2px 14px", text: "Page views (not people). Signed-in members fire many views navigating the app — that's why in-app page views run high; it's app engagement, not website traffic." }));
    // New vs returning signed-in people — a newly-activated member is first-ever authed in this window.
    if (ovSum(s.logged_in_new) || ovSum(s.logged_in_returning)) {
      mountChart(ovChartCard(body, "Logged-in visitors · new vs returning", 240), function () {
        return ovBase(data.days, [
          { name: "New", data: s.logged_in_new, color: "#1f7a4d", stack: "li" },
          { name: "Returning", data: s.logged_in_returning, color: "#9cc4b0", stack: "li" },
        ]);
      });
    }
    if (!k.visits) body.appendChild(el("div", { class: "cf-muted", style: "font-size:.82rem;margin:8px 2px", text: "No website visits recorded for this month yet." }));
    body.appendChild(ovBreakdown("Top sources", data.breakdowns.sources));
    body.appendChild(ovBreakdown("Top pages", data.breakdowns.top_pages));
    body.appendChild(ovBreakdown("Devices", data.breakdowns.by_device));
  }
  function ovBookings(body, data, cur) {
    var s = data.series, k = data.kpis;
    body.appendChild(card([window.CRMUI.stats([
      { value: k.bookings, label: "Bookings" },
      { value: k.member_bookings, label: "Member-covered" },
    ])]));
    mountChart(ovChartCard(body, "Bookings per day · by type"), function () {
      return ovBase(data.days, [
        { name: "Court", data: s.bookings_court, color: "#1f7a4d", stack: "b" },
        { name: "Lesson", data: s.bookings_lesson, color: "#e0a63c", stack: "b" },
        { name: "Class", data: s.bookings_class, color: "#4a7fb5", stack: "b" },
      ]);
    });
    body.appendChild(el("div", { class: "cf-muted", style: "font-size:.8rem;margin-top:8px", text: "Reconciles with Money → Bookings by day (confirmed / completed / no-show)." }));
  }
  function ovRevenue(body, data, cur) {
    var s = data.series, k = data.kpis;
    body.appendChild(card([window.CRMUI.stats([
      { value: money(k.revenue_gross_minor, cur), label: "Gross" },
      { value: money(k.revenue_net_minor, cur), label: "Net" },
      { value: money(k.refunded_minor, cur), label: "Refunded" },
    ])]));
    mountChart(ovChartCard(body, "Revenue per day"), function () {
      return ovBase(data.days, [
        { name: "Net", type: "bar", data: s.revenue_net_minor.map(mjr), color: "#1f7a4d" },
        { name: "Gross", type: "line", data: s.revenue_gross_minor.map(mjr), color: "#c79a3e" },
      ], { money: cur });
    });
    body.appendChild(el("div", { class: "cf-muted", style: "font-size:.8rem;margin-top:8px", text: "Gross ties out to Money → Sales by day. Net = gross − refunds." }));
  }
  function ovMembers(body, data, cur) {
    var s = data.series, k = data.kpis;
    body.appendChild(card([window.CRMUI.stats([
      { value: k.active_members, label: "Active members" },
      { value: k.payg_active, label: "PAYG players · 30d" },
      { value: k.trials_active, label: "Trials live" },
      { value: k.new_clients, label: "New clients" },
    ])]));
    // ── HERO: membership composition, stacked by type (paid tiers + Trial). Sums to Active members.
    var tiers = s.tier_series || {};
    var tnames = Object.keys(tiers);
    // Order: paid tiers (alpha) → untiered 'Member' → 'Trial' last, so the stack reads bottom-up sensibly.
    tnames.sort(function (a, b) { var r = function (x) { return x === "Trial" ? 2 : x === "Member" ? 1 : 0; }; return r(a) - r(b) || a.localeCompare(b); });
    var cmap = ovTierColors(tnames);
    if (tnames.length && ovSum([].concat.apply([], tnames.map(function (n) { return tiers[n]; })))) {
      mountChart(ovChartCard(body, "Membership composition · active by type", 300), function () {
        return ovBase(data.days, tnames.map(function (n) {
          return { name: n, data: tiers[n], type: "line", stack: "mix", area: true, color: cmap[n] };
        }));
      });
      var tc = k.tier_current || {};
      var pairs = tnames.filter(function (n) { return (tc[n] || 0) > 0; }).map(function (n) { return { name: n, value: tc[n], color: cmap[n] }; });
      if (pairs.length) mountChart(ovChartCard(body, "Current mix", 260), function () { return ovPieOption(pairs); });
    } else {
      body.appendChild(card([window.CRMUI.sectionHead("Membership composition"), el("div", { class: "cf-empty", text: "No active memberships this month yet." })]));
    }
    // Net growth: joined (up) vs cancelled (drawn negative) per day.
    mountChart(ovChartCard(body, "Net growth · joined vs cancelled", 240), function () {
      return ovBase(data.days, [
        { name: "Joined", data: s.members_joined, color: "#1f7a4d" },
        { name: "Cancelled", data: (s.members_cancelled || []).map(function (v) { return -(v || 0); }), color: "#d9694a" },
      ]);
    });
    // ── Trial funnel: started vs lapsed per day + the rolling conversion rate.
    var rate = k.trial_conversion_rate;
    body.appendChild(card([window.CRMUI.stats([
      { value: k.trials_started_month, label: "Started · this month" },
      { value: (rate == null ? "—" : rate + "%"), label: "Conversion · all-time" },
      { value: k.trials_converted, label: "Converted ever" },
    ])]));
    if (ovSum(s.trials_started) || ovSum(s.trials_lapsed)) {
      mountChart(ovChartCard(body, "Trial funnel · started vs lapsed", 240), function () {
        return ovBase(data.days, [
          { name: "Started", data: s.trials_started, color: "#4a7fb5" },
          { name: "Lapsed", data: (s.trials_lapsed || []).map(function (v) { return -(v || 0); }), color: "#c79a3e" },
        ]);
      });
    }
    mountChart(ovChartCard(body, "New clients per day", 220), function () {
      return ovBase(data.days, [{ name: "New clients", data: s.new_clients, color: "#1f7a4d" }]);
    });
    // Trial cohort curves — lazy-loaded (its own multi-month endpoint, not the month payload).
    ovTrialCohorts(body);
  }
  // Trial→paid conversion by START-MONTH cohort: a compact table with 14d / 30d / ever rates.
  async function ovTrialCohorts(body) {
    var box = card([window.CRMUI.sectionHead("Trial cohorts · conversion by start month")]);
    box.appendChild(el("div", { class: "cf-loading", text: "Loading…" }));
    body.appendChild(box);
    var d;
    try { d = await window.AdminAPI.trialCohorts(6); }
    catch (e) { UI.clear(box); box.appendChild(window.CRMUI.sectionHead("Trial cohorts")); box.appendChild(el("div", { class: "cf-empty", text: UI.errMsg(e) })); return; }
    UI.clear(box);
    box.appendChild(window.CRMUI.sectionHead("Trial cohorts · conversion by start month"));
    var cohorts = (d.cohorts || []).filter(function (c) { return c.started > 0; });
    if (!cohorts.length) { box.appendChild(el("div", { class: "cf-empty", text: "No trials started in the last 6 months yet." })); return box; }
    box.appendChild(el("div", { class: "cf-muted", style: "font-size:.8rem;margin:-4px 0 8px", text: "Of the trials that STARTED each month, how many became paying members — within 14 days, 30 days, or ever." }));
    var scroller = el("div", { style: "overflow-x:auto" });
    var tbl = el("table", { style: "width:100%;border-collapse:collapse;font-size:.88rem;min-width:360px" });
    var head = el("tr", {});
    ["Month", "Started", "≤14 days", "≤30 days", "Ever"].forEach(function (h, i) {
      head.appendChild(el("th", { style: "text-align:" + (i ? "right" : "left") + ";padding:6px 8px;border-bottom:1px solid var(--line,#e5e7eb);color:var(--muted);font-weight:600", text: h }));
    });
    tbl.appendChild(head);
    function cell(txt, right) { return el("td", { style: "padding:6px 8px;border-bottom:1px solid var(--line,#f0f2ef);text-align:" + (right ? "right" : "left"), text: txt }); }
    function pct(n, r) { return (r == null ? "—" : (n + " · " + r + "%")); }
    cohorts.forEach(function (c) {
      var tr = el("tr", {});
      tr.appendChild(cell(monthLabel(c.month), false));
      tr.appendChild(cell(String(c.started), true));
      tr.appendChild(cell(pct(c.conv_14, c.rate_14), true));
      tr.appendChild(cell(pct(c.conv_30, c.rate_30), true));
      tr.appendChild(cell(pct(c.conv_ever, c.rate_ever), true));
      tbl.appendChild(tr);
    });
    scroller.appendChild(tbl); box.appendChild(scroller);
    return box;
  }
  function ovExperience(body, data, cur) {
    var s = data.series, k = data.kpis;
    var prom = k.nps_promoters || 0, detr = k.nps_detractors || 0, tot = k.nps_responses || 0;
    var pass = Math.max(0, tot - prom - detr);
    body.appendChild(card([window.CRMUI.stats([
      { value: (k.nps_score == null ? "—" : k.nps_score), label: "NPS score" },
      { value: tot, label: "Feedback responses" },
      { value: (tot ? Math.round(prom / tot * 100) + "%" : "—"), label: "Promoters" },
    ])]));
    if (!tot) { body.appendChild(el("div", { class: "cf-empty", text: "No feedback responses this month yet. The /feedback page (post-lesson + review emails) writes them here." })); return; }
    // Review/feedback funnel: promoters (4–5★) are routed to the Google review CTA; detractors (1–3★)
    // to the private form. Real data from core.nps_response via the gated feedback page.
    mountChart(ovChartCard(body, "Feedback sentiment · this month", 260), function () {
      return ovPieOption([
        { name: "Promoters → Google review", value: prom, color: "#1f7a4d" },
        { name: "Passives", value: pass, color: "#c79a3e" },
        { name: "Detractors → private form", value: detr, color: "#d9694a" },
      ]);
    });
    mountChart(ovChartCard(body, "Feedback responses per day", 240), function () {
      return ovBase(data.days, [{ name: "Responses", data: s.nps_responses, color: "#1f7a4d" }]);
    });
    body.appendChild(el("div", { class: "cf-muted", style: "font-size:.8rem;margin:8px 2px", text: "Promoters are sent to your Google review page — those click-throughs show as a “review_click” conversion in the Acquisition tab (GA4). Actual Google review counts need a Google Business Profile feed (not yet connected)." }));
  }
  // A generic label→value list card (reused for channels / pages / geo / queries). `rows` =
  // [{label, value, sub?}] — `sub` is an optional dimmed line under the label (e.g. "pos 12 · 4 clicks").
  function ovMetricList(title, rows, opts) {
    opts = opts || {};
    var c = card([window.CRMUI.sectionHead(title)]);
    if (opts.note) c.appendChild(el("div", { class: "cf-muted", style: "font-size:.8rem;margin:-4px 0 8px", text: opts.note }));
    if (!rows || !rows.length) { c.appendChild(el("div", { class: "cf-empty", text: "No data in the window." })); return c; }
    var l = el("div", { class: "cf-list" });
    rows.forEach(function (r) {
      var main = [el("div", { class: "cf-item-t", text: r.label || "—" })];
      if (r.sub) main.push(el("div", { class: "cf-item-s", text: r.sub }));
      l.appendChild(el("div", { class: "cf-item" }, [
        el("div", { class: "cf-item-main" }, main),
        el("span", { style: "font-weight:700;white-space:nowrap", text: (opts.fmt ? opts.fmt(r.value) : Math.round(r.value || 0)) }),
      ]));
    });
    c.appendChild(l); return c;
  }
  function ovInt(v) { return Math.round(v || 0).toLocaleString(); }
  // ---- ACQUISITION (Google: GA4 + Search Console, from the marketing-digest ingest) --------------
  // Reads the LATEST snapshot in core.web_daily via /api/insights/web-metrics. Dark (a friendly
  // "not connected" state) until the daily digest first pushes — no Google creds ever touch Render.
  async function ovAcquisition(body) {
    var box = card([window.CRMUI.sectionHead("Acquisition · Google"), el("div", { class: "cf-loading", text: "Loading…" })]);
    body.appendChild(box);
    var w;
    try { w = await window.AdminAPI.webMetrics(); }
    catch (e) { UI.clear(box); box.appendChild(window.CRMUI.sectionHead("Acquisition · Google")); box.appendChild(el("div", { class: "cf-empty", text: UI.errMsg(e) })); return; }
    UI.clear(box);
    if (!w || !w.connected) {
      box.appendChild(window.CRMUI.sectionHead("Acquisition · Google"));
      box.appendChild(el("div", { class: "cf-empty", text: "Google data isn't connected yet. It lights up automatically once the daily marketing digest runs its first push (GA4 traffic + Search Console rankings). No setup needed here." }));
      return;
    }
    // Move the freshness stamp to the top of the body and drop the placeholder card.
    body.removeChild(box);
    body.appendChild(el("div", { class: "cf-muted", style: "font-size:.82rem;margin:2px 2px 12px", text: "Google data as of " + w.as_of + " · GA4 last " + (w.ga4.window_days || 7) + " days · Search Console last " + (w.gsc.window_days || 28) + " days." }));

    // ── GA4: traffic + how they arrive.
    var g = w.ga4 || {}, t = g.totals || {};
    body.appendChild(card([window.CRMUI.sectionHead("GA4 · website traffic"), window.CRMUI.stats([
      { value: ovInt(t.active_users), label: "Active users" },
      { value: ovInt(t.sessions), label: "Sessions" },
      { value: ovInt(t.page_views), label: "Page views" },
    ])]));
    if ((g.channels || []).length) {
      var cmap = ovTierColors((g.channels).map(function (r) { return r.label; }));
      var pairs = g.channels.map(function (r) { return { name: r.label, value: r.value, color: cmap[r.label] }; });
      mountChart(ovChartCard(body, "How visitors arrive · sessions by channel", 280), function () { return ovPieOption(pairs); });
    }
    body.appendChild(ovMetricList("Top landing pages", g.top_pages, { fmt: ovInt }));
    if ((g.geo || []).length) body.appendChild(ovMetricList("Where they are · users by city", g.geo, { fmt: ovInt }));
    if ((g.conversions || []).length) body.appendChild(ovMetricList("Conversions · key events", g.conversions, { fmt: ovInt, note: "Sign-up + booking + purchase events GA4 counts as conversions." }));

    // ── Cross-check: GA4 vs our own first-party beacon (a health ribbon, not an exact reconciliation).
    var x = w.cross_check;
    if (x) {
      body.appendChild(card([window.CRMUI.sectionHead("Cross-check · GA4 vs our beacon"), window.CRMUI.stats([
        { value: (x.ga4_sessions == null ? "—" : ovInt(x.ga4_sessions)), label: "GA4 sessions" },
        { value: ovInt(x.beacon_public_views), label: "Beacon views" },
        { value: ovInt(x.beacon_public_visitors), label: "Beacon visitors" },
      ])]));
      body.appendChild(el("div", { class: "cf-muted", style: "font-size:.8rem;margin:-2px 2px 12px", text: "Two independent measurements of public traffic over the last " + x.window_days + " days. They measure slightly different things (GA4 sessions vs our page views / visitors), so treat this as a sanity check that both are alive and roughly agree — not an exact match." }));
    }

    // ── Search Console: what they find you for.
    var gs = w.gsc || {}, gt = gs.totals || {};
    body.appendChild(card([window.CRMUI.sectionHead("Search Console · organic search"), window.CRMUI.stats([
      { value: ovInt(gt.clicks), label: "Clicks" },
      { value: ovInt(gt.impressions), label: "Impressions" },
      { value: (gt.ctr == null ? "—" : (gt.ctr + "%")), label: "CTR" },
      { value: (gt.position == null ? "—" : gt.position), label: "Avg position" },
    ])]));
    body.appendChild(ovMetricList("Top queries", (gs.top_queries || []).map(function (r) {
      return { label: r.label, value: r.value, sub: (r.impressions != null ? (ovInt(r.impressions) + " impr") : "") + (r.position != null ? (" · pos " + r.position) : "") };
    }), { fmt: function (v) { return ovInt(v) + " clicks"; } }));
    body.appendChild(ovMetricList("🎯 Striking-distance queries", (gs.striking || []).map(function (r) {
      return { label: r.label, value: r.value, sub: (r.position != null ? ("pos " + r.position) : "") + (r.clicks != null ? (" · " + ovInt(r.clicks) + " clicks") : "") };
    }), { fmt: function (v) { return ovInt(v) + " impr"; }, note: "You rank page 1–2 for these — a post or page tweak nudges them to the top. The highest-value thing to write next." }));
  }
  async function ovCourts(body) {
    var box = card([window.CRMUI.sectionHead("Court utilisation"), el("div", { class: "cf-loading", text: "Loading…" })]);
    body.appendChild(box);
    try {
      var u = await window.AdminAPI.courtUtilisation(30);
      UI.clear(box);
      box.appendChild(window.CRMUI.sectionHead("Court utilisation · last 30 days"));
      box.appendChild(el("div", { class: "cf-muted", style: "font-size:.85rem;margin:-4px 0 10px", text: (u.overall_pct == null ? "Set court playing hours to see utilisation." : ("Overall " + u.overall_pct + "% of open court-hours booked. Cold cells are quiet slots to fill.")) }));
      box.appendChild(utilHeatmap(u));
    } catch (e) { UI.clear(box); box.appendChild(window.CRMUI.sectionHead("Court utilisation")); box.appendChild(el("div", { class: "cf-empty", text: UI.errMsg(e) })); }
  }
  // A dependency-free CSS-grid heatmap: 7 weekday rows x hour columns, cells shaded by utilisation %
  // (or booking intensity where hours aren't set). Reuses cf-* tokens; scrolls on narrow screens.
  function utilHeatmap(u) {
    var cells = u.cells || [], byKey = {}, minH = 23, maxH = 6, has = false, maxBooked = 0;
    cells.forEach(function (c) {
      byKey[c.weekday + ":" + c.hour] = c;
      if (c.available_hours > 0 || c.booked_hours > 0) { has = true; minH = Math.min(minH, c.hour); maxH = Math.max(maxH, c.hour); }
      if (c.booked_hours > maxBooked) maxBooked = c.booked_hours;
    });
    if (!has) { minH = 6; maxH = 21; }
    var days = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"], hours = [];
    for (var h = minH; h <= maxH; h++) hours.push(h);
    function color(c) {
      if (!c) return "var(--canvas,#f1f4ef)";
      if (c.pct != null) return "rgba(31,122,77," + (0.10 + 0.85 * (c.pct / 100)).toFixed(2) + ")";
      if (c.booked_hours > 0 && maxBooked > 0) return "rgba(31,122,77," + (0.10 + 0.7 * (c.booked_hours / maxBooked)).toFixed(2) + ")";
      return "var(--canvas,#f1f4ef)";
    }
    var scroller = el("div", { style: "overflow-x:auto" });
    var grid = el("div", { style: "display:grid;grid-template-columns:auto repeat(" + hours.length + ",1fr);gap:3px;min-width:" + (60 + hours.length * 26) + "px" });
    grid.appendChild(el("div", {}));
    hours.forEach(function (hr) { grid.appendChild(el("div", { style: "font-size:10px;color:var(--muted);text-align:center", text: (hr < 10 ? "0" : "") + hr })); });
    days.forEach(function (dn, wd) {
      grid.appendChild(el("div", { style: "font-size:11px;color:var(--muted);align-self:center;padding-right:6px", text: dn }));
      hours.forEach(function (hr) {
        var c = byKey[wd + ":" + hr];
        var tip = dn + " " + hr + ":00 — " + (c ? (c.pct != null ? (c.pct + "% · " + c.booked_hours + "/" + c.available_hours + "h") : (c.booked_hours + "h booked")) : "closed");
        grid.appendChild(el("div", { title: tip, style: "height:22px;border-radius:4px;background:" + color(c) }));
      });
    });
    scroller.appendChild(grid);
    return scroller;
  }

  window.AdminApp = { start: start };
})();

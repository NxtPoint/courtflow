// coach_app.js — the COACH app: a mobile-first, bottom-nav SPA that orbits the FULL CLIENT RECORD
// with drill-through on EVERY event. Same DNA as the client app (client.js): one shell, hash router,
// instant section switches, capability-driven detail pages. Reuses CoachAPI / CRMUI / ServiceEditor /
// CoachUI / the cf-* design system. Non-coaches are redirected to the client app.
(function () {
  var UI, el, principal = null, view;
  var PROFILE = null, COACH_RES = null;
  var money = function (m, c) { return UI.money(m || 0, c || "ZAR"); };
  function go(h) { location.hash = h; }

  // ---- boot ----------------------------------------------------------------
  async function start() {
    UI = window.UI; el = UI.el;
    await window.TFAuth.ready();
    if (!window.TFAuth.isAuthed()) { await window.TFAuth.requireAuth(); return; }
    // Fetch the coach profile IN PARALLEL with whoami so first paint isn't gated on a second
    // cross-region round trip (Starter removed cold starts; the round-trips remain).
    var pendingProfile = window.CoachAPI.profile().catch(function () { return null; });
    try { principal = await window.API.whoami(); }
    catch (e) { if (e.status === 401) await window.TFAuth.requireAuth(); return; }
    if (!principal) return;
    var role = principal.role;
    if (role !== "coach" && role !== "club_admin" && role !== "platform_admin") { location.href = "/portal"; return; }
    if (role === "coach") {
      try { var ob = await window.CoachAPI.onboarding(); if (ob && !ob.completed) { location.href = "/coach-onboarding.html"; return; } } catch (e) {}
    }
    if (!principal.club_id) { document.body.innerHTML = '<div style="padding:40px;font-family:Inter">No club resolved.</div>'; return; }
    renderShell();
    window.addEventListener("hashchange", route);
    try { var pf = await pendingProfile; if (pf) { PROFILE = pf.profile || {}; paintAvatar(); } } catch (e) {}
    route();
  }

  function coachName() { return (PROFILE && (PROFILE.display_name || [PROFILE.first_name, PROFILE.surname].filter(Boolean).join(" "))) || (principal && principal.email ? principal.email.split("@")[0] : "Coach"); }
  function initials() { var n = coachName().trim().split(/\s+/); return ((n[0] || "C")[0] + (n.length > 1 ? n[n.length - 1][0] : "")).toUpperCase(); }
  function paintAvatar() { var a = document.getElementById("cf-avatar"); if (a) a.textContent = initials(); }

  // ONE shared account menu (UI.menu) on the top-right avatar — Edit profile / Switch profile / Sign out.
  function openAccountMenu(anchor) {
    UI.menu(anchor, [
      { label: "Edit profile", onClick: function () { go("#/profile"); } },
      { label: "Switch profile", onClick: function () { window.TFAuth.signOut().then(function () { location.href = "/login"; }); } },
      "-",
      { label: "Sign out", tone: "danger", onClick: function () { window.TFAuth.signOut().then(function () { location.reload(); }); } },
    ]);
  }

  // ---- shell ---------------------------------------------------------------
  var NAV = [
    { k: "home", ic: "⌂", label: "Home" },
    { k: "schedule", ic: "📅", label: "Schedule" },
    { k: "clients", ic: "👥", label: "Clients" },
    { k: "money", ic: "💰", label: "Money" },
    { k: "setup", ic: "⚙", label: "Setup" },
  ];
  function renderShell() {
    document.body.classList.add("cf-app");
    if (!document.getElementById("cf-appbar")) {
      document.body.insertBefore(el("div", { class: "cf-appbar", id: "cf-appbar" }, [
        el("div", { class: "cf-brand", style: "cursor:pointer", title: "Home", onclick: function () { go("#/"); } }, [el("span", { class: "cf-logo", text: "NP" }), el("span", { text: "Coach" })]),
        el("span", { class: "cf-spacer" }),
        el("div", { class: "cf-bell-host", id: "cf-bell" }),
        el("div", { class: "cf-avatar", id: "cf-avatar", text: initials(), title: "Account", onclick: function (ev) { openAccountMenu(ev.currentTarget); } }),
      ]), document.body.firstChild);
      mountBell(document.getElementById("cf-bell"));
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
  function mountBell(h) { if (!h) return; if (window.Notifications) { window.Notifications.mount(h); return; } var s = document.createElement("script"); s.src = "/js/notifications.js"; s.onload = function () { if (window.Notifications) window.Notifications.mount(h); }; document.head.appendChild(s); }
  function loadScript(src) { return new Promise(function (res, rej) { var s = document.createElement("script"); s.src = src; s.onload = res; s.onerror = function () { rej(new Error("Failed to load " + src)); }; document.head.appendChild(s); }); }
  async function ensureClassDeps() { if (!window.ClassUI) await loadScript("/js/class_ui.js"); }

  // ---- router --------------------------------------------------------------
  function route() {
    var parts = (location.hash || "").replace(/^#\/?/, "").split("/").filter(Boolean);
    var top = parts[0] || "home";
    setActive(["home", "schedule", "clients", "money", "setup"].indexOf(top) >= 0 ? top :
      (top === "client" ? "clients" : ((top === "event" || top === "class" || top === "roster") ? "schedule" : (top === "service" ? "setup" : ""))));
    window.scrollTo(0, 0);
    if (top === "home") return renderHome();
    if (top === "schedule") return renderSchedule();
    if (top === "clients") return renderClients();
    if (top === "client") return renderClient(parts[1]);
    if (top === "event") return renderEvent(parts[1]);
    if (top === "roster") return renderRoster(parts[1]);
    if (top === "class") return renderClassEvent(parts[1]);
    if (top === "txn") return renderTxn(parts[1]);
    // RETIRED 2026-08-09 — the settlement block moved onto the Money P&L (Widgets.Earnings), so a
    // coach sees ONE screen and it is the SAME one the owner sees of him. #/money/statement is kept
    // as a redirect so an existing link does not dead-end.
    if (top === "money") return renderMoney();
    if (top === "setup") return renderSetup(parts[1]);
    if (top === "service") return renderService(parts[1]);
    if (top === "profile") return renderProfilePage();
    if (top === "hours") return renderHoursPage();
    return renderHome();
  }

  // ---- helpers -------------------------------------------------------------
  function set(node) { view.style.opacity = 0; UI.clear(view); view.appendChild(node); requestAnimationFrame(function () { view.style.transition = "opacity .16s"; view.style.opacity = 1; }); }
  function loading() {
    var n = el("div", { class: "cf-loading", style: "min-height:200px", text: "Loading…" });
    set(n);
    setTimeout(function () { if (n.isConnected && n.textContent === "Loading…") n.textContent = "Still loading — one moment…"; }, 7000);
  }
  var card = window.UI.card, backBar = window.UI.backBar, kv = window.UI.kv;   // shared (FRONTEND-STANDARDISATION Wave 1)
  var TYPE_LABEL = { court: "Court", lesson: "Lesson", class: "Class" };
  function typeLabel(t) { return TYPE_LABEL[t] || "Session"; }
  function timeRange(b) { try { return UI.fmtTime(b.starts_at) + "–" + UI.fmtTime(b.ends_at); } catch (e) { return ""; } }
  var statusChip = window.UI.statusChip;   // shared status vocabulary (Wave 1/3 consolidation)
  function money2(m, c) { return money(m, c); }
  // month state (shared by Home/Clients/Money)
  var MONTH = null;
  function thisMonthKey() { var d = new Date(); return d.getFullYear() + "-" + String(d.getMonth() + 1).padStart(2, "0"); }
  function shiftMonth(ym, d) { var p = ym.split("-"); var dt = new Date(parseInt(p[0], 10), parseInt(p[1], 10) - 1 + d, 1); return dt.getFullYear() + "-" + String(dt.getMonth() + 1).padStart(2, "0"); }
  function monthLabel(ym) { var p = ym.split("-"); try { return new Date(p[0], parseInt(p[1], 10) - 1, 1).toLocaleDateString(undefined, { month: "long", year: "numeric" }); } catch (e) { return ym; } }
  function monthNav(onChange) {
    return el("div", { class: "cf-row", style: "gap:6px;align-items:center" }, [
      el("button", { class: "cf-btn cf-btn-sm", text: "‹", onclick: function () { MONTH = shiftMonth(MONTH, -1); onChange(); } }),
      el("span", { class: "cf-chip", text: monthLabel(MONTH) }),
      el("button", { class: "cf-btn cf-btn-sm", text: "›", onclick: function () { MONTH = shiftMonth(MONTH, 1); onChange(); } }),
    ]);
  }
  function ensureMonth() { if (!MONTH) MONTH = thisMonthKey(); }
  function act(fn, ok, then) { fn().then(function () { UI.toast(ok, "info"); (then || route)(); }, function (e) { UI.toast(UI.errMsg(e), "error"); }); }

  // ---- HOME (the business pulse + today) -----------------------------------
  // No approval queue: a lesson is never "waiting" for a coach any more (one lesson flow — it holds
  // its slot and the settlement confirms it). He is NOTIFIED instead, and reschedules or cancels
  // from the booking itself.
  async function renderHome() {
    ensureMonth(); loading();
    var ck = {}, today = [];
    try { ck = await window.CoachAPI.cockpit(MONTH); } catch (e) {}
    var tk = UI.dateKey(new Date());
    try { today = (await window.API.bookings({ as_coach: 1, date_from: tk, date_to: tk })).bookings || []; } catch (e) {}
    var k = ck.kpis || {}, cur = "ZAR";
    var wrap = el("div", {});
    wrap.appendChild(el("div", { class: "cf-greet" }, [
      el("div", {}, [el("h1", { text: greet() + ", " + coachName().split(" ")[0] }), el("p", { text: "Here's your business." }),
        el("div", { class: "cf-row", style: "gap:8px;margin-top:10px;flex-wrap:wrap" }, [
          el("button", { class: "cf-btn cf-btn-sm", text: "Edit profile", onclick: function () { go("#/profile"); } }),
        ])]),
      el("span", { class: "cf-greet-plan", text: monthLabel(MONTH) }),
    ]));

    // Business KPIs
    var kpiCard = card([
      el("div", { class: "cf-row", style: "justify-content:space-between;align-items:center;margin-bottom:8px" }, [
        el("h2", { style: "margin:0", text: "This month" }), monthNav(renderHome),
      ]),
      window.CRMUI.stats([
        { value: money(k.billed_minor, cur), label: "Total billed" },
        { value: money(k.net_minor, cur), label: "Earned (net)" },
        { value: (k.lessons_count || 0), label: "Lessons" },
        { value: (k.hours != null ? k.hours : 0), label: "Hours" },
        { value: (k.fill_rate_pct != null ? k.fill_rate_pct + "%" : "—"), label: "Fill rate" },
      ]),
    ]);
    if ((k.arrears_owed_minor || 0) > 0) kpiCard.appendChild(el("div", { class: "cf-muted", style: "margin-top:8px;font-size:.85rem", text: "Outstanding on client tabs: " + money(k.arrears_owed_minor, cur) + " — chase it up in Money." }));
    wrap.appendChild(kpiCard);

    // Today
    var todayCard = card([el("div", { class: "cf-row", style: "justify-content:space-between;align-items:center;margin-bottom:8px" }, [
      el("h2", { style: "margin:0", text: "Today" }),
      el("a", { href: "#/schedule", class: "cf-muted", style: "font-size:.85rem", text: "Schedule ›" }),
    ])]);
    var realToday = today.filter(function (b) { return ["confirmed", "held", "completed"].indexOf(b.status) >= 0; });
    if (!realToday.length) todayCard.appendChild(el("div", { class: "cf-empty", text: "No sessions today." }));
    else { var tl = el("div", { class: "cf-list" }); realToday.forEach(function (b) { tl.appendChild(eventRow(b)); }); todayCard.appendChild(tl); }
    wrap.appendChild(todayCard);

    // Quick actions
    // A past lesson or class he ran is logged from Schedule → "Log past session" (lessons reopened to
    // coaches 2026-12-11, the owner's call; classes since 2026-10-31).
    wrap.appendChild(el("div", { class: "cf-row", style: "gap:8px;margin-top:4px" }, [
      el("button", { class: "cf-btn cf-btn-primary cf-btn-block", text: "+ Book a client in", onclick: function () { bookForClient(false); } }),
    ]));
    set(wrap);
  }
  function greet() { var h = new Date().getHours(); return h < 12 ? "Good morning" : h < 18 ? "Good afternoon" : "Good evening"; }

  // A booking row (schedule/today/client history) → drills into the event story.
  function eventRow(b) {
    return el("div", { class: "cf-item cf-item-tap", onclick: function () { go("#/event/" + b.id); } }, [
      el("span", { class: "cf-chip " + b.booking_type, text: typeLabel(b.booking_type) }),
      el("div", { class: "cf-item-main" }, [
        el("div", { class: "cf-item-t", text: (b.booked_by_name || b.court_name || typeLabel(b.booking_type)) }),
        el("div", { class: "cf-item-s", text: UI.fmtDate(b.starts_at) + " · " + timeRange(b) + (b.court_name ? " · " + b.court_name : "") }),
      ]),
      statusChip(b.status),
    ]);
  }

  // ---- SCHEDULE (agenda + time-off + book-for-client) ----------------------
  // ---- SCHEDULE — the shared Widgets.Calendar over the WHOLE CLUB (courts · lessons · classes),
  // so a coach sees court usage + open gaps to book, not just their own diary. Court/Coach filters
  // (pick yourself to narrow to your own lessons). A lesson YOU run drills into the ONE event story;
  // every other block is view-only occupancy. GOLDEN RULE: the SAME calendar the admin uses — only
  // the data adapter (master feed) + filter lists differ. (Was a self-only hand-rolled week grid.)
  var DIARY_LISTS = null;
  async function ensureDiaryLists() {
    if (DIARY_LISTS) return DIARY_LISTS;
    var courts = [], coaches = [];
    try {
      var rs = (await window.API.resources()).resources || [];
      courts = rs.filter(function (r) { return r.kind === "court" && r.is_active !== false; })
                 .map(function (r) { return { id: r.id, name: r.name || "Court" }; });
      coaches = rs.filter(function (r) { return r.kind === "coach" && r.coach_user_id; })
                  .map(function (r) { return { id: r.coach_user_id, name: r.name || "Coach" }; });
    } catch (e) {}
    DIARY_LISTS = { courts: courts, coaches: coaches };
    return DIARY_LISTS;
  }
  async function renderSchedule() {
    var wrap = el("div", {});
    wrap.appendChild(el("div", { class: "cf-row", style: "align-items:center;gap:8px;margin-bottom:2px;flex-wrap:wrap" }, [
      el("h1", { style: "margin:0", text: "Schedule" }),
      el("span", { class: "cf-spacer" }),
      el("button", { class: "cf-btn cf-btn-sm", text: "Log past session", onclick: function () { bookForClient(true); } }),
      el("button", { class: "cf-btn cf-btn-sm cf-btn-primary", text: "+ Book a client", onclick: function () { bookForClient(false); } }),
    ]));
    wrap.appendChild(el("p", { class: "cf-muted", style: "margin:0 0 6px;font-size:.85rem", text: "The whole club’s diary — courts, lessons & classes. Filter by court or coach (pick yourself) to spot open gaps to book." }));
    var calHost = el("div", {});
    wrap.appendChild(calHost);
    var toCard = card([el("div", { class: "cf-row", style: "justify-content:space-between;align-items:center;margin-bottom:6px" }, [
      el("h2", { style: "margin:0", text: "Time off" }),
      el("button", { class: "cf-btn cf-btn-sm", text: "+ Block time", onclick: timeOffModal }),
    ])]);
    toCard.style.marginTop = "16px";
    toCard.appendChild(el("div", { id: "coach-timeoff", class: "cf-loading", text: "Loading…" }));
    wrap.appendChild(toCard);
    set(wrap);
    loadTimeOff();
    var lists = await ensureDiaryLists();
    window.Widgets.Calendar.mount(calHost, {
      grid: true,                 // Day view = the resource-timeline grid (courts + coaches as columns)
      date: UI.dateKey(new Date()),
      coachId: principal.user_id, // default to "just me"; clear the Coach dropdown to "All" for the whole club
      filterBar: { courts: lists.courts, coaches: lists.coaches },
      data: { events: function (r) { return window.API.master({ date_from: r.from, date_to: r.to }).then(function (x) { return x.events || []; }); } },
      onNavigate: function (ev) {
        var t = String(ev.booking_type || ev.kind || "").toLowerCase();
        var mine = String(ev.coach_user_id) === String(principal.user_id);
        // A coach can only open the event story for a lesson THEY run (the story API is self-scoped);
        // for everyone else's bookings we show read-only occupancy so they can still see the slot.
        if (t === "lesson" && ev.id && mine) { go("#/event/" + ev.id); return; }
        // A CLASS they run opens its ROSTER (their check-in / no-show list).
        if (t === "class" && ev.id && mine) { go("#/roster/" + ev.id); return; }
        var info = ev.resource_name || (t === "class" ? "Class" : (t === "lesson" ? "Lesson" : "Court booking"));
        try { info += " · " + UI.fmtRange(ev.starts_at, ev.ends_at); } catch (e) {}
        if (ev.status) info += " · " + ev.status;
        UI.toast(info, "info");
      },
    });
  }
  async function loadTimeOff() {
    var box = document.getElementById("coach-timeoff"); if (!box) return;
    try {
      var rows = (await window.CoachAPI.timeOff()).time_off || [];
      UI.clear(box);
      if (!rows.length) { box.appendChild(el("div", { class: "cf-empty", text: "No time blocked." })); return; }
      var l = el("div", { class: "cf-list" });
      rows.forEach(function (r) {
        l.appendChild(el("div", { class: "cf-item" }, [
          el("div", { class: "cf-item-main" }, [el("div", { class: "cf-item-t", text: UI.fmtDate(r.starts_at) + " – " + UI.fmtDate(r.ends_at) }), el("div", { class: "cf-item-s", text: r.reason || "" })]),
          el("button", { class: "cf-btn cf-btn-sm cf-btn-danger", text: "Remove", onclick: function () { window.CoachAPI.deleteTimeOff(r.id).then(function () { UI.toast("Removed.", "info"); loadTimeOff(); }, function (e) { UI.toast(UI.errMsg(e), "error"); }); } }),
        ]));
      });
      box.appendChild(l);
    } catch (e) { UI.clear(box); box.appendChild(el("div", { class: "cf-empty", text: UI.errMsg(e) })); }
  }
  async function timeOffModal() {
    var m = modal("Block time off");
    var res = await ensureCoachResource();
    var s = el("input", { class: "cf-input", type: "datetime-local" });
    var e = el("input", { class: "cf-input", type: "datetime-local" });
    var reason = el("input", { class: "cf-input", placeholder: "Reason (optional)" });
    m.body.appendChild(el("div", { class: "cf-field" }, [el("label", { text: "From" }), s]));
    m.body.appendChild(el("div", { class: "cf-field" }, [el("label", { text: "To" }), e]));
    m.body.appendChild(el("div", { class: "cf-field" }, [el("label", { text: "Reason" }), reason]));
    m.body.appendChild(el("div", { class: "cf-row", style: "justify-content:flex-end;gap:8px;margin-top:10px" }, [
      el("button", { class: "cf-btn", text: "Close", onclick: m.close }),
      el("button", { class: "cf-btn cf-btn-primary", text: "Block", onclick: function () {
        if (!s.value || !e.value || !res) { UI.toast("Pick a from/to time.", "warn"); return; }
        window.TFAuth.apiJSON("/api/diary/time-off", { method: "POST", body: { resource_id: res, starts_at: new Date(s.value).toISOString(), ends_at: new Date(e.value).toISOString(), reason: reason.value } })
          .then(function () { UI.toast("Time blocked.", "info"); m.close(); loadTimeOff(); }, function (er) { UI.toast(UI.errMsg(er), "error"); });
      } }),
    ]));
  }
  async function ensureCoachResource() {
    if (COACH_RES) return COACH_RES;
    try { var rs = (await window.API.resources()).resources || []; var mine = rs.filter(function (r) { return r.kind === "coach" && String(r.coach_user_id) === String(principal.user_id); })[0]; COACH_RES = mine ? mine.id : null; } catch (e) {}
    return COACH_RES;
  }

  // Book a client in (lesson with me, or a court) — the on-behalf flow.
  // Book a client in = pick the client, then hand off to the ONE booking widget (window.BookFlow) in
  // on-behalf mode — the SAME flow clients use (service · duration · time · payment), coach locked to
  // self, no Yoco (staff collect at court / pack / account). GOLDEN RULE: one booking widget per role.
  async function bookForClient(backdate) {
    if (!window.BookFlow) { UI.toast("Booking module still loading — try again in a moment.", "warn"); return; }
    var m = modal(backdate ? "Log a past session" : "Book a client in");
    var selected = null;
    var searchInp = el("input", { class: "cf-input", placeholder: "Search client by name or email…" });
    var resultsBox = el("div", { class: "cf-list", style: "max-height:180px;overflow:auto" });
    var chosenBox = el("div", {});
    var guest = el("input", { class: "cf-input", placeholder: "Guest name (walk-in, no account)" });

    function renderChosen() {
      UI.clear(chosenBox);
      if (selected) {
        searchInp.style.display = "none"; resultsBox.style.display = "none"; guest.disabled = true;
        chosenBox.appendChild(el("div", { class: "cf-item" }, [
          el("div", { class: "cf-item-main" }, [
            el("div", { class: "cf-item-t", text: selected.name }),
            el("div", { class: "cf-item-s", text: [selected.email, selected.phone].filter(Boolean).join(" · ") || "—" }),
          ]),
          el("button", { class: "cf-btn cf-btn-sm cf-btn-ghost", text: "Change", onclick: function () { selected = null; searchInp.value = ""; UI.clear(resultsBox); renderChosen(); searchInp.focus(); } }),
        ]));
      } else {
        searchInp.style.display = ""; resultsBox.style.display = ""; guest.disabled = false;
      }
    }
    var tmr;
    searchInp.addEventListener("input", function () {
      clearTimeout(tmr);
      var q = searchInp.value.trim();
      if (q.length < 2) { UI.clear(resultsBox); return; }
      tmr = setTimeout(function () {
        window.CoachAPI.searchMembers(q).then(function (r) {
          UI.clear(resultsBox);
          var ms = (r && r.members) || [];
          if (!ms.length) { resultsBox.appendChild(el("div", { class: "cf-empty", style: "padding:8px", text: "No match — or use a guest name below." })); return; }
          ms.forEach(function (mem) {
            resultsBox.appendChild(el("div", { class: "cf-item cf-item-tap", onclick: function () { selected = mem; renderChosen(); } }, [
              el("div", { class: "cf-item-main" }, [
                el("div", { class: "cf-item-t", text: mem.name }),
                el("div", { class: "cf-item-s", text: [mem.email, mem.phone].filter(Boolean).join(" · ") }),
              ]),
            ]));
          });
        }, function () {});
      }, 250);
    });

    m.body.appendChild(el("p", { class: "cf-muted", style: "margin:0 0 8px;font-size:.85rem", text: backdate
      ? "Pick the client, then the lesson or class that already happened (one you ran) and how they'll pay — they're billed and you're credited. A lesson from a month already invoiced goes on their next invoice."
      : "Pick the client, then choose the service, time and payment on the next screen — the same booking flow clients use." }));
    m.body.appendChild(el("div", { class: "cf-field" }, [el("label", { text: "Client" }), searchInp, resultsBox, chosenBox]));
    m.body.appendChild(el("div", { class: "cf-field" }, [el("label", { text: "…or guest name (walk-in, no account)" }), guest]));
    m.body.appendChild(el("div", { class: "cf-row", style: "justify-content:flex-end;gap:8px;margin-top:10px" }, [
      el("button", { class: "cf-btn", text: "Close", onclick: m.close }),
      el("button", { class: "cf-btn cf-btn-primary", text: "Continue →", onclick: function () {
        var onBehalf = null;
        if (selected && selected.email) onBehalf = { name: selected.name, email: selected.email, user_id: selected.user_id };
        else if (guest.value.trim()) onBehalf = { name: guest.value.trim() };
        else { UI.toast("Search & pick a client, or enter a guest name.", "warn"); return; }
        m.close();
        window.BookFlow.start(principal, "lesson", {
          onBehalf: onBehalf,
          coachLock: principal.user_id,            // the coach books their OWN lessons
          backdate: !!backdate,                    // BACK-CAPTURE: a coach logs his own past lesson or class
          backTo: "#/schedule",
          onDone: function () { location.hash = "#/schedule"; route(); },
          // Auto-route to the client's prepaid pack with this coach (draw, not a new charge). The
          // coach endpoint is self-scoped, so the coachId arg is unused here.
          loadPackages: function (uid, coachId) { return window.CoachAPI.clientPackages(uid).then(function (r) { return (r && r.packages) || []; }); },
        });
      } }),
    ]));
    renderChosen();
  }

  // ---- CLIENTS (list → full record) ---------------------------------------
  async function renderClients() {
    ensureMonth(); loading();
    var clients = [], money = {}, packs = [], unpaid = null;
    try {
      var pair = await Promise.all([
        window.CoachAPI.clients({}),
        window.CoachAPI.money(MONTH).catch(function () { return { clients: [] }; }),   // same fold as Money tab
        (window.CoachAPI.packages ? window.CoachAPI.packages() : Promise.resolve({ packages: [] })).catch(function () { return { packages: [] }; }),
        window.CoachAPI.statement(MONTH).catch(function () { return null; }),   // the owed tab, all months
      ]);
      unpaid = ((pair[3] && pair[3].arrears_items) || []).filter(function (a) { return a.status === "owed"; });
      clients = pair[0].clients || [];
      ((pair[1] && pair[1].clients) || []).forEach(function (m) { money[String(m.client_user_id)] = m; });
      packs = (pair[2] && pair[2].packages) || [];
    } catch (e) {}
    var wrap = el("div", {});
    wrap.appendChild(el("div", { class: "cf-row", style: "justify-content:space-between;align-items:center;margin-bottom:8px" }, [
      el("h1", { style: "margin:0", text: "Clients" }),
      el("div", { class: "cf-row", style: "gap:8px;align-items:center" }, [
        el("button", { class: "cf-btn cf-btn-sm cf-btn-primary", text: "+ New client", onclick: newClientModal }),
        monthNav(renderClients),
      ]),
    ]));
    wrap.appendChild(el("p", { class: "cf-muted", style: "margin:-2px 0 12px;font-size:.85rem", text: "Everyone who trains with you — what they've paid and still owe this month. Tap for their full record." }));

    // UNPAID — every lesson/class still owed to you, ANY month (the list below is this month only),
    // by client, biggest first. Tap → their record: collect, discount, write off, send a reminder.
    if (unpaid && unpaid.length) {
      var byC = {}, order = [], tot = 0;
      unpaid.forEach(function (a) {
        var k = String(a.client_user_id || "_");
        if (!byC[k]) { byC[k] = { id: a.client_user_id, name: a.client_name || "Client", n: 0, amt: 0, oldest: a.starts_at }; order.push(k); }
        byC[k].n += 1; byC[k].amt += (a.gross_minor || 0); tot += (a.gross_minor || 0);
        if (a.starts_at && (!byC[k].oldest || a.starts_at < byC[k].oldest)) byC[k].oldest = a.starts_at;
      });
      order.sort(function (x, y) { return byC[y].amt - byC[x].amt; });
      wrap.appendChild(el("h2", { style: "margin:4px 0 6px;font-size:1rem", text: "Unpaid · " + money2(tot) }));
      var uc = el("div", { class: "cf-card", style: "padding:6px 14px" }), ul = el("div", { class: "cf-list" });
      order.forEach(function (k) {
        var u = byC[k];
        ul.appendChild(el("div", { class: "cf-item cf-item-tap", onclick: function () { if (u.id) go("#/client/" + u.id); } }, [
          el("div", { class: "cf-item-main" }, [
            el("div", { class: "cf-item-t", text: u.name }),
            el("div", { class: "cf-item-s", text: u.n + " unpaid" + (u.oldest ? " · oldest " + new Date(u.oldest).toLocaleDateString(undefined, { day: "numeric", month: "short" }) : "") }),
          ]),
          el("span", { class: "cf-chip held", text: money2(u.amt) }),
        ]));
      });
      uc.appendChild(ul); wrap.appendChild(uc);
    }

    // Prepaid packages — clients who bought a pack WITH you (already funded); a lesson you book for
    // them draws it down instead of raising a new charge. Tap → their full record.
    if (packs.length) {
      wrap.appendChild(el("h2", { style: "margin:4px 0 6px;font-size:1rem", text: "Prepaid packages" }));
      var pc = el("div", { class: "cf-card", style: "padding:6px 14px" }), pl = el("div", { class: "cf-list" });
      packs.forEach(function (p) {
        pl.appendChild(el("div", { class: "cf-item cf-item-tap", onclick: function () { if (p.client_user_id) go("#/client/" + p.client_user_id); } }, [
          el("div", { class: "cf-avatar", style: "width:34px;height:34px;font-size:.8rem", text: (p.client_name || "?").slice(0, 1).toUpperCase() }),
          el("div", { class: "cf-item-main" }, [
            el("div", { class: "cf-item-t", text: p.client_name || "Client" }),
            el("div", { class: "cf-item-s", text: (p.label || "Lesson pack") }),
          ]),
          el("span", { class: "cf-chip", text: p.sessions_remaining + " left" }),
        ]));
      });
      pc.appendChild(pl); wrap.appendChild(pc);
      wrap.appendChild(el("h2", { style: "margin:16px 0 6px;font-size:1rem", text: "All clients" }));
    }
    if (!clients.length) wrap.appendChild(el("div", { class: "cf-empty", text: "No clients yet." }));
    else {
      var c = el("div", { class: "cf-card", style: "padding:6px 14px" }), l = el("div", { class: "cf-list" });
      clients.forEach(function (cl) {
        var m = money[String(cl.user_id)] || {};
        l.appendChild(el("div", { class: "cf-item cf-item-tap", onclick: function () { go("#/client/" + cl.user_id); } }, [
          el("div", { class: "cf-avatar", style: "width:34px;height:34px;font-size:.8rem", text: clInitials(cl) }),
          el("div", { class: "cf-item-main" }, [
            el("div", { class: "cf-item-t", text: clName(cl) }),
            el("div", { class: "cf-item-s", text: (cl.lessons_count || 0) + " lessons · paid " + money2(m.paid_minor) }),
          ]),
          (m.outstanding_minor ? el("span", { class: "cf-chip held", text: money2(m.outstanding_minor) }) : el("span", { class: "cf-muted", text: "›" })),
        ]));
      });
      c.appendChild(l); wrap.appendChild(c);
    }
    set(wrap);
  }
  // The ONE shared new-client modal (CRMUI.createClientModal — same component the admin uses).
  function newClientModal() {
    window.CRMUI.createClientModal({
      onCreate: function (body) { return window.CoachAPI.createClient(body); },
      onDone: function (res) { if (res && res.user_id) go("#/client/" + res.user_id); else renderClients(); },
    });
  }
  function clName(c) { return [c.first_name, c.surname].filter(Boolean).join(" ").trim() || c.email || "Client"; }
  function clInitials(c) { var n = clName(c).split(/\s+/); return ((n[0] || "C")[0] + (n.length > 1 ? n[n.length - 1][0] : "")).toUpperCase(); }

  // The client record — the ONE shared widget (Widgets.ClientRecord), SAME as admin + client. COACH
  // scope is a strict FILTER: the composer returns only THIS coach's own bookings (events) + coaching
  // money fold + packages + coaching, and OMITS everything else server-side (membership, card payments,
  // full-club statement, dependents, refunds, PII, activity). Golden rule: one widget, role = config.
  function renderClient(userId) {
    var host = el("div", {});
    set(host);
    // The ONE widget owns its own month pager now — no external monthNav.
    window.Widgets.ClientRecord.mount(host, {
      scope: { id: userId, role: "coach" },
      back: { label: "Clients", hash: "#/clients" },
      fields: { showDetails: false, showDependents: false, showActivity: false, showEvents: false,
                showPackages: true, showCoaching: true, showBookings: true },
      data: { get: function (i, m) { return window.CoachAPI.client360(i, m).then(function (r) { return r.person; }); } },
      onNavigate: function (t) {
        if (!t || !t.id) return;
        if (t.kind === "person") go("#/client/" + t.id);
        else if (t.kind === "class") go("#/class/" + t.id);
        else go("#/event/" + t.id);   // lesson/court booking → the coach's ONE event story
      },
      actions: {
        // Coaching arrears — collect / discount (the same handler the event story uses).
        collect: { manual: true, run: function (it) { arr(it.id, "collect", function () { renderClient(userId); }); } },
        discount: { manual: true, run: function (it) { arr(it.id, "discount", function () { renderClient(userId); }, it); } },
        arrears_write_off: { manual: true, run: function (it) { arr(it.id, "writeoff", function () { renderClient(userId); }); } },
        send_reminder: {
          confirm: "Email this client what they still owe you from EARLIER months (this month is invoiced on the 1st), with a link to pay online?",
          run: function () { return window.CoachAPI.issueInvoice(userId); },
          done: function (_c, res) { return (res && res.notified) ? "Reminder sent." : "Nothing overdue from earlier months — no reminder sent."; },
        },
      },
    });
  }
  async function arr(id, action, then, it) {
    try {
      if (!id) { UI.toast("No coaching charge to act on.", "warn"); return; }
      if (action === "collect") { await window.CoachAPI.arrearsCollected(id); UI.toast("Marked collected.", "info"); }
      else if (action === "discount") { var v = window.prompt("New amount (e.g. 250.00):", (((it && it.gross_minor) || 0) / 100).toFixed(2)); if (v === null) return; var f = parseFloat(v); if (isNaN(f) || f < 0) { UI.toast("Enter a valid amount.", "warn"); return; } await window.CoachAPI.arrearsAdjust(id, { gross_minor: Math.round(f * 100) }); UI.toast("Discounted.", "info"); }
      else { var r = window.prompt("Write off this lesson? Reason (shown to the client & club):", ""); if (r === null) return; await window.CoachAPI.arrearsAdjust(id, { status: "written_off", reason: r }); UI.toast("Written off.", "info"); }
      if (then) then();
    } catch (e) { UI.toast(UI.errMsg(e), "error"); }
  }

  // ---- EVENT STORY (the drill-through heart) -------------------------------
  // The ONE shared transaction detail (Widgets.TransactionDetail). Coach wires its action handlers;
  // rescheduleModal/arr below are the coach action UIs. (FRONTEND-STANDARDISATION Wave 2.)
  function renderEvent(id) {
    var host = el("div", {});
    set(host);
    window.Widgets.TransactionDetail.mount(host, {
      role: "coach",
      scope: { id: id },
      fields: { showCoach: false },   // the coach IS the coach — no coach row on their own session
      data: { get: function (i) { return window.CoachAPI.bookingStory(i).then(function (r) { return r.booking; }); } },
      chargeActions: window.CRMUI.chargeActions(),
      onNavigate: function (t) { if (t.kind === "person") go("#/client/" + t.id); },
      actions: {
        mark_completed: { done: "Marked completed.", run: function (b) { return window.API.setBookingStatus(b.id, { status: "completed" }); } },
        mark_no_show: { done: "Marked no-show.", run: function (b) { return window.API.setBookingStatus(b.id, { status: "no_show" }); } },
        reschedule: { manual: true, run: function (b) { rescheduleModal(b, function () { renderEvent(id); }); } },
        add_player: { manual: true, run: function (b) { window.CRMUI.addLessonPlayerModal({ searchFn: function (q) { return window.API.searchBookingMembers(q); }, onSubmit: function (payload) { return window.API.addBookingPlayer(b.id, payload); }, onDone: function () { renderEvent(id); } }); } },
        cancel: { tone: "danger", back: true, confirm: "Cancel this session?", done: "Cancelled.", run: function (b) { return window.API.cancelBooking(b.id, { reason: "coach cancelled" }); } },
        add_to_calendar: { manual: true, run: function (b) { addToCalendar(b.ics_url); } },
        // Coaching money (arrears) — coach's write_off is the COACHING write-off, so it belongs in the
        // Coaching group (override the widget's default "Client charge" placement for this key).
        collect: { group: "Coaching charge", manual: true, run: function (b) { arr(b.arrears.id, "collect", function () { renderEvent(id); }); } },
        discount: { group: "Coaching charge", manual: true, run: function (b) { arr(b.arrears.id, "discount", function () { renderEvent(id); }, b.arrears); } },
        write_off: { group: "Coaching charge", tone: "danger", manual: true, run: function (b) { arr(b.arrears.id, "writeoff", function () { renderEvent(id); }); } },
      },
    });
  }
  // A CLASS enrolment's event story — the SAME shared widget (Widgets.TransactionDetail) over the class
  // sibling reader (CoachAPI.classStory → enrolment_story), so a class drills to the fold + Transactions
  // just like a lesson. The coach can take the client out (until the class ends) and collect /
  // discount / write off the seat's charge — the SAME handlers a lesson uses (arr).
  function renderClassEvent(id) {
    var host = el("div", {});
    set(host);
    window.Widgets.TransactionDetail.mount(host, {
      role: "coach",
      scope: { id: id },
      fields: { showCoach: false },
      data: { get: function (i) { return window.CoachAPI.classStory(i).then(function (r) { return r.booking; }); } },
      onNavigate: function (t) { if (t.kind === "person") go("#/client/" + t.id); },
      actions: {
        receipt: { manual: true, run: function (b) { var oid = b.charge && b.charge.order_id; if (oid) window.open("/receipt.html?order=" + encodeURIComponent(oid), "_blank"); } },
        add_to_calendar: { manual: true, run: function (b) { addToCalendar(b.ics_url); } },
        cancel: { tone: "danger", back: true, confirm: "Take this client out of the class? Their seat is freed and an unpaid charge is cancelled.", done: "Removed from the class.", run: function (b) { return window.API.cancelEnrolment(b.class_session_id, { user_id: b.player_user_id }); } },
        collect: { group: "Coaching charge", manual: true, run: function (b) { arr(b.arrears.id, "collect", function () { renderClassEvent(id); }); } },
        discount: { group: "Coaching charge", manual: true, run: function (b) { arr(b.arrears.id, "discount", function () { renderClassEvent(id); }, b.arrears); } },
        write_off: { group: "Coaching charge", tone: "danger", manual: true, run: function (b) { arr(b.arrears.id, "writeoff", function () { renderClassEvent(id); }); } },
      },
    });
  }
  // The class ROSTER page — a coach opens their own class from the schedule → the enrolled list, each
  // with Check-in / No-show (reuses CoachAPI.classRoster + classAttendance; the diary route gates it to
  // the class's own coach). Same shape as the admin roster; a player drills to the coach's client record.
  function renderRoster(sessionId) {
    loading();
    function rosterRow(p) {
      var chip = p.status === "attended" ? el("span", { class: "cf-chip confirmed", text: "Checked in" })
               : p.status === "no_show" ? el("span", { class: "cf-chip cf-btn-danger", text: "No-show" })
               : el("span", { class: "cf-chip held", text: "Enrolled" });
      var mark = function (attended) {
        window.CoachAPI.classAttendance(sessionId, { user_id: p.user_id, attended: attended })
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
      // Same payment chip the admin roster shows — the coach taking the register is usually the one
      // who can actually collect, so they must see an unpaid seat too.
      var pay = p.payment_label
        ? el("span", { class: "cf-chip" + (p.unpaid ? " cf-btn-danger" : ""), text: p.payment_label })
        : null;
      var main = el("div", { class: "cf-item-main" + (p.user_id ? " cf-item-tap" : "") }, [
        el("div", { class: "cf-item-t", text: p.name || p.email || "Player" }),
        el("div", { class: "cf-item-s", text: [p.email, p.phone].filter(Boolean).join(" · ") || "—" }),
        p.unpaid ? el("div", { class: "cf-item-s", style: "color:var(--danger,#b3261e);font-weight:600",
                               text: "Not paid — checking in will put this on their statement." }) : null,
      ].filter(Boolean));
      if (p.user_id) main.addEventListener("click", function () { go("#/client/" + p.user_id); });
      return el("div", { class: "cf-item" }, [main,
        el("div", { class: "cf-row", style: "gap:8px;align-items:center" },
           [pay, chip, acts].filter(Boolean))]);
    }
    window.CoachAPI.classRoster(sessionId).then(function (r) {
      var sess = r.session || {}, enrolled = r.enrolled || [], waitlisted = r.waitlisted || [];
      var when = "";
      try { when = UI.fmtDate(sess.starts_at) + " · " + UI.fmtTime(sess.starts_at) + "–" + UI.fmtTime(sess.ends_at); } catch (e) {}
      var present = enrolled.filter(function (p) { return p.status === "attended"; }).length;
      var wrap = el("div", {}, [backBar("Schedule", "#/schedule")]);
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
    }, function (e) { set(el("div", {}, [backBar("Schedule", "#/schedule"), el("div", { class: "cf-empty", text: UI.errMsg(e) })])); });
  }

  function btn(text, tone, onclick) { return el("button", { class: "cf-btn cf-btn-sm" + (tone ? " cf-btn-" + tone : ""), text: text, onclick: onclick }); }
  function rescheduleModal(b, then) {
    CRMUI.rescheduleModal({ booking: b, onDone: then || route });
  }

  // ---- MONEY (the coach's slice of the ONE shared Widgets.Earnings) --------------
  // Money IS Widgets.Earnings, coach scope — the SAME widget the admin mounts, just filtered to this
  // coach. Money band (fold + You-keep/Commission/Net-balance) + By service + By client, each drilling to
  // the shared transaction record (lesson→event, class→class, pack→txn). The coach's own refund-request
  // queue is appended as homeExtra (a decision, not a log). No fork — admin is this view, aggregated.
  function renderMoney() {
    ensureMonth();
    var host = el("div", {});
    set(host);
    window.Widgets.Earnings.mount(host, {
      scope: { role: "coach" }, title: "Money", month: MONTH,
      data: {
        coachPnl: function (_coachId, m) { MONTH = m || MONTH; return window.CoachAPI.revenueMe(m); },
        clients: function (opts) { return window.CoachAPI.earningsClients(opts); },
        txns: function (opts) { return window.CoachAPI.earningsTransactions(opts); },
      },
      onNavigate: function (t) {
        if (!t || !t.id) return;
        if (t.kind === "event") go("#/event/" + t.id);
        else if (t.kind === "class") go("#/class/" + t.id);
        else if (t.kind === "txn") go("#/txn/" + t.id);
        else if (t.kind === "person") go("#/client/" + t.id);
      },
      homeExtra: function () {
        var box = el("div", {});
        // THE SETTLEMENT STATEMENT. The P&L above answers "how am I doing"; this answers "what do we
        // owe each other, and which sessions is that made of" — the coach-side of a client invoice.
        var c = card([
          el("h2", { style: "margin:0 0 6px", text: "Your statement" }),
          el("p", { class: "cf-muted", style: "margin:-2px 0 8px;font-size:.85rem", text:
            "Sessions by client and day, where each payment sits, and the net between you and the club." }),
          el("div", { class: "cf-row", style: "justify-content:flex-end" }, [
            el("button", { class: "cf-btn cf-btn-primary cf-btn-sm", text: "Open statement",
              onclick: function () { go("#/money/statement"); } }),
          ]),
        ]);
        box.appendChild(c);
        box.appendChild(disputesCard());
        return box;
      },
    });
  }

  // The coach's OWN settlement statement — the SAME shared widget the admin opens for any coach.
  // Role is the only difference: this one says "you", and has no payout action (the club records that).
  // The coach's pending refund-request queue — an ACTION card below the earnings (a dispute is a decision
  // the coach makes on their own lesson). Async-fills so the widget can append it synchronously.
  function disputesCard() {
    var host = el("div", {});
    window.CoachAPI.refundRequests("pending").then(function (r) {
      var disputes = (r && r.requests) || [];
      if (!disputes.length) return;
      var dc = card([el("h2", { style: "margin:0 0 6px", text: "Refund requests" }), el("p", { class: "cf-muted", style: "margin:-2px 0 8px;font-size:.85rem", text: "A client asked for a refund on your lesson — you decide." })]);
      dc.appendChild(window.CRMUI.lineItems(disputes.map(function (rq) { return { id: rq.id, gross_minor: (rq.amount_minor != null ? rq.amount_minor : rq.order_amount_minor), currency: rq.currency_code, _n: rq.requester_name || "A client", _s: [rq.item_description || "Lesson", rq.reason ? "“" + rq.reason + "”" : ""].filter(Boolean).join(" · ") }; }), {
        currency: "ZAR", label: function (it) { return it._n; }, sub: function (it) { return it._s; }, empty: "None.",
        actions: [{ label: "Approve", tone: "primary", onClick: function (it) { decideDispute(it.id, "approve"); } }, { label: "Decline", tone: "danger", onClick: function (it) { decideDispute(it.id, "decline"); } }],
      }));
      host.appendChild(dc);
    }, function () {});
    return host;
  }
  // A standalone order the coach earned (a pack they sold) — the SAME shared record, read-only + receipt.
  function renderTxn(orderId) {
    var host = el("div", {});
    set(host);
    window.Widgets.TransactionDetail.mount(host, {
      role: "coach",
      scope: { id: orderId },
      fields: { showCoach: false },
      data: { get: function (i) { return window.CoachAPI.orderRecord(i).then(function (r) { return r.booking; }); } },
      onNavigate: function (t) { if (t.kind === "person") go("#/client/" + t.id); },
      actions: {
        receipt: { manual: true, run: function (b) { if (b.order_id) window.open("/receipt.html?order=" + encodeURIComponent(b.order_id), "_blank"); } },
      },
    });
  }
  async function decideDispute(id, action) {
    var isA = action === "approve";
    var note = window.prompt(isA ? "Approve this refund? The client is refunded and your commission reversed.\n\nNote (optional):" : "Decline this refund?\n\nReason (shown to the client):", "");
    if (note === null) return;
    try { if (isA) await window.CoachAPI.approveRefund(id, { note: note }); else await window.CoachAPI.declineRefund(id, { note: note }); UI.toast(isA ? "Approved." : "Declined.", "info"); renderMoney(); }
    catch (e) { UI.toast(UI.errMsg(e), "error"); }
  }

  // ---- SETUP — the shared Widgets.Setup shell (same gold standard as the owner). The coach sees ONLY
  // their own things; they cannot touch club profile / courts / memberships. FRONTEND-STD Wave 6. ----
  var COACH_SETUP = [
    { key: "myprofile", label: "Your profile", desc: "Photo, bio, languages, visibility", href: "#/profile" },
    { key: "myhours", label: "Weekly hours", desc: "When you're available to coach", href: "#/hours" },
    { key: "services", label: "Services & pricing", desc: "Your lessons & classes — prices, payment, packages",
      mount: function (h) { window.Widgets.ServiceList.mount(h, { role: "coach", userId: principal.user_id, kinds: ["lesson", "class"], allowCreate: true, onCreate: newServiceModal }); } },
    { key: "classes", label: "Classes", desc: "Create, schedule & manage rosters", mount: mountCoachClasses },
    { key: "commission", label: "Club commission", desc: "What the club keeps on your coaching", mount: mountCoachCommission },
  ];
  // THE COURT AUDIT appears ONLY for someone an admin has listed as a reviewer (the server refuses
  // anyone else regardless) — so an ordinary coach never sees it. Same widget as the admin console.
  window.TFAuth.apiJSON("/api/admin/timesheet/access").then(function (a) {
    if (!a || !a.allowed) return;
    COACH_SETUP.push({ key: "audit", label: "Court audit", desc: "Booked versus seen on court — review a coach's day",
      mount: function (h) { window.Widgets.Timesheet.mount(h, {}); } });
    if ((location.hash || "").indexOf("#/setup") === 0) route();
  }, function () {});
  function renderSetup(section) {
    var host = el("div", {});
    set(host);
    window.Widgets.Setup.mount(host, {
      active: section, sections: COACH_SETUP, backHash: "#/setup",
      onOpen: function (k) { go("#/setup/" + k); },
      title: "Setup", intro: "Your profile, services, classes and commission.",
    });
  }
  function mountCoachClasses(host) {
    UI.clear(host);
    var c = card([el("div", { class: "cf-row", style: "justify-content:space-between;align-items:center;margin-bottom:6px" }, [
      el("h2", { style: "margin:0", text: "Classes" }),
      el("button", { class: "cf-btn cf-btn-sm cf-btn-primary", text: "+ New class", onclick: openNewClass }),
    ])]);
    c.appendChild(el("p", { class: "cf-muted", style: "margin:-2px 0 8px;font-size:.85rem", text: "Create a class, schedule its sessions, and manage rosters & attendance. Scheduled sessions appear on your calendar and become bookable by clients." }));
    c.appendChild(el("div", { id: "coach-cls-list" }, [el("div", { class: "cf-loading", text: "Loading classes…" })]));
    c.appendChild(el("div", { id: "coach-cls-sessions" }));
    host.appendChild(c);
    loadClasses();
  }
  function mountCoachCommission(host) {
    UI.clear(host);
    host.appendChild(el("div", { class: "cf-loading", text: "Loading…" }));
    window.CoachAPI.commission().then(function (cm) {
      UI.clear(host);
      if (cm && cm.effective_pct != null) host.appendChild(card([el("h2", { style: "margin:0 0 6px", text: "Club commission" }), el("p", { class: "cf-muted", style: "margin:0;font-size:.88rem", text: "The club keeps " + cm.effective_pct + "% of your coaching. You keep " + (100 - cm.effective_pct) + "%. (Set by the club.)" })]));
      else host.appendChild(el("div", { class: "cf-empty", text: "No commission set by the club." }));
    }, function (e) { UI.clear(host); host.appendChild(el("div", { class: "cf-empty", text: UI.errMsg(e) })); });
  }
  // ---- Classes (management) — ClassUI + CoachAPI, blueprint ported from the old console ----------
  async function loadClasses() {
    var box = document.getElementById("coach-cls-list"); if (!box) return;
    try { await ensureClassDeps(); } catch (e) { UI.clear(box); box.appendChild(el("div", { class: "cf-empty", text: UI.errMsg(e) })); return; }
    window.CoachAPI.classes().then(function (r) {
      UI.clear(box);
      window.ClassUI.renderClassList({ host: box, classes: r.classes || [],
        onEdit: function (c) { window.ClassUI.openClassForm({ api: window.CoachAPI, title: "Edit class", cls: c, onSaved: function () { loadClasses(); } }); },
        onSchedule: function (c) { openSchedule(c); }, onSessions: function (c) { showSessions(c); } });
    }).catch(function (e) { UI.clear(box); box.appendChild(el("div", { class: "cf-empty", text: UI.errMsg(e) })); });
  }
  function openNewClass() {
    ensureClassDeps().then(function () {
      window.ClassUI.openClassForm({ api: window.CoachAPI, title: "New class", onSaved: function () { loadClasses(); } });
    }).catch(function (e) { UI.toast(UI.errMsg(e), "error"); });
  }
  function openSchedule(c) {
    window.ClassUI.openScheduleForm({ api: window.CoachAPI,
      cls: { resource_id: c.resource_id, name: c.name, capacity: c.capacity, duration_minutes: c.duration_minutes, court_resource_ids: c.court_resource_ids },
      onSaved: function () { loadClasses(); showSessions(c); } });
  }
  // Tap a class on the calendar → its roster (enrolled/waitlist + attendance). c is a diary.classes session.
  function openClassRoster(c) {
    ensureClassDeps().then(function () {
      window.ClassUI.openRoster({ api: window.CoachAPI, cls: { name: c.class_name || "Class" },
        session: { session_id: c.id, starts_at: c.starts_at, ends_at: c.ends_at } });
    }).catch(function (e) { UI.toast(UI.errMsg(e), "error"); });
  }
  function showSessions(c) {
    var host = document.getElementById("coach-cls-sessions"); if (!host) return;
    UI.clear(host);
    host.appendChild(el("div", { style: "margin-top:14px" }, [el("h3", { style: "margin:0 0 6px", text: "Sessions · " + (c.name || "Class") }), el("div", { id: "coach-cls-sessions-body" })]));
    window.ClassUI.renderSessions({ api: window.CoachAPI, cls: { resource_id: c.resource_id, name: c.name, capacity: c.capacity }, host: document.getElementById("coach-cls-sessions-body") });
  }
  function newServiceModal() {
    var m = modal("New service");
    var name = el("input", { class: "cf-input", placeholder: "e.g. Private lesson" });
    var dur = el("select", { class: "cf-input" }, [30, 45, 60, 90, 120].map(function (d) { return el("option", { value: String(d), text: d + " min" }); })); dur.value = "60";
    var price = el("input", { class: "cf-input", type: "number", placeholder: "Price e.g. 400" });
    m.body.appendChild(el("div", { class: "cf-field" }, [el("label", { text: "Name" }), name]));
    m.body.appendChild(el("div", { class: "cf-field" }, [el("label", { text: "Duration" }), dur]));
    m.body.appendChild(el("div", { class: "cf-field" }, [el("label", { text: "Price (per session)" }), price]));
    m.body.appendChild(el("div", { class: "cf-row", style: "justify-content:flex-end;gap:8px;margin-top:10px" }, [
      el("button", { class: "cf-btn", text: "Close", onclick: m.close }),
      el("button", { class: "cf-btn cf-btn-primary", text: "Create", onclick: function () {
        var p = parseFloat(price.value); if (!name.value.trim() || isNaN(p) || p < 0) { UI.toast("Add a name and price.", "warn"); return; }
        window.CoachAPI.createService({ name: name.value.trim(), duration_minutes: parseInt(dur.value, 10), amount_minor: Math.round(p * 100) })
          .then(function (res) { UI.toast("Service created.", "info"); m.close(); if (res && res.service && res.service.product_id) go("#/service/" + res.service.product_id); else renderSetup(); }, function (e) { UI.toast(UI.errMsg(e), "error"); });
      } }),
    ]));
  }
  // Mount the full-screen Service Editor (save & close → back to Setup).
  function renderService(id) {
    UI.clear(view);
    if (window.ServiceEditor) window.ServiceEditor.open(id, { host: view, onClose: function () { go("#/setup"); } });
    else { location.href = "/coach.html"; }
  }

  // ---- PROFILE + HOURS (full-screen editors, Save & close) ----------------
  async function renderProfilePage() {
    loading();
    var data = {};
    try { var ob = await window.CoachAPI.onboarding(); data = (ob && ob.profile) || {}; try { var pr = await window.CoachAPI.profile(); if (pr && pr.profile) data = Object.assign({}, data, pr.profile); } catch (e) {} } catch (e) {}
    var wrap = el("div", {});
    wrap.appendChild(backBar("Setup", "#/setup"));
    wrap.appendChild(el("h1", { style: "margin:0 0 12px", text: "Edit profile" }));
    var host = el("div", {}); wrap.appendChild(host);
    // Sign out lives in the top-right account menu now (not a button at the bottom of the profile).
    set(wrap);
    if (window.CoachUI) window.CoachUI.profile(host, data, { saveLabel: "Save & close", onSaved: function () { UI.toast("Saved.", "info"); reloadProfile(); go("#/setup"); } });
    else host.appendChild(el("div", { class: "cf-empty", text: "Profile editor unavailable." }));
  }
  async function renderHoursPage() {
    loading();
    var data = {};
    try { var ob = await window.CoachAPI.onboarding(); data = (ob && ob.hours) || {}; } catch (e) {}
    var wrap = el("div", {});
    wrap.appendChild(backBar("Setup", "#/setup"));
    wrap.appendChild(el("h1", { style: "margin:0 0 12px", text: "Weekly hours" }));
    var host = el("div", {}); wrap.appendChild(host); set(wrap);
    if (window.CoachUI) window.CoachUI.hours(host, data, { saveLabel: "Save & close", onSaved: function () { UI.toast("Hours saved.", "info"); go("#/setup"); } });
    else host.appendChild(el("div", { class: "cf-empty", text: "Hours editor unavailable." }));
  }
  async function reloadProfile() { try { PROFILE = (await window.CoachAPI.profile()).profile || PROFILE; paintAvatar(); } catch (e) {} }

  // ---- modal + misc --------------------------------------------------------
  var modal = function (t) { return UI.modal(t, { lg: true }); };   // shared (Wave 1)
  var toLocal = window.UI.toLocal, addToCalendar = window.UI.addToCalendar;

  window.CoachApp = { start: start };
})();

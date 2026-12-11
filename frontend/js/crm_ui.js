// crm_ui.js — the SHARED reporting / CRM component library (coach + owner consoles, Phase A4).
//
// Vanilla-JS, render-only components: each takes plain data (+ callbacks) and returns a DOM node
// (or opens an overlay), so the coach console (their slice) and the owner console (the whole club)
// render IDENTICALLY from the same primitives — the thing that guarantees reuse across the two
// flows. No data fetching here (the consoles fetch + pass data in). Reuses the existing cf-*
// design system: cf-stats/cf-stat (KPIs), cf-bars (trend), cf-table/.num, cf-list/cf-item,
// cf-summary, cf-chip, cf-btn*, and a small cf-drawer-* slide-over added to app.css.
//
// Depends on window.UI (el, money, fmtDate, fmtRange, esc, clear, toast). Load AFTER ui.js.
(function () {
  var UI = window.UI, el = function () { return UI.el.apply(UI, arguments); };
  function money(m, cur) { return UI.money(m, cur || "ZAR"); }

  // ---- CFIntent: hit or match, in ONE place -----------------------------------
  // The vocabulary was duplicated in four files and had already drifted into nonsense: "Social hit"
  // and "Practice" both read as hitting, so the only option that read as a MATCH was "Competitive"
  // — and a member who just wanted a relaxed game had nothing honest to pick. Tomo's split is the
  // real one: some want to hit and never play a match, some want a match and never just hit.
  //
  // So the ladder runs HIT -> FRIENDLY MATCH -> COMPETITIVE MATCH: the two poles at the ends, a
  // genuine middle, and every rung says whether a score is being kept — the single fact that
  // decides whether two strangers had a good afternoon.
  //
  // It lives here, not in widgets/game.js, because booking.js asks the question in all THREE SPAs
  // and game.js only loads in the client one. The stored keys are untouched (the DB CHECK is
  // social/practice/competitive) — this renames only what a human reads.
  var INTENT_OPTIONS = [
    { key: "practice",    label: "Just a hit",       hint: "Rally and drills, no score" },
    { key: "social",      label: "A friendly match", hint: "We play points, nothing serious" },
    { key: "competitive", label: "Competitive",      hint: "Proper sets, keep score" },
  ];
  // The OTHER axis, in the same module for the same reason: the admin games list printed
  // play_format raw, so an owner read "practice" — which on that axis means ON MY OWN, a seat count
  // of one, not a hit with somebody. Two axes, one word, and the raw value was the misleading one.
  // `both` is what the profile screen's "Either" saves, and it was MISSING here — so the players
  // list fell through to the raw value and rendered a lowercase "both" beside a capitalised
  // "Singles" (seen live 2026-08-12). The fallthrough is deliberate for genuinely unknown keys, and
  // that is exactly why a known-but-unmapped one hides in it.
  var FORMAT_WORD = { singles: "Singles", doubles: "Doubles", both: "Singles or doubles",
                      practice: "On their own" };

  window.CFIntent = {
    OPTIONS: INTENT_OPTIONS,
    format: function (key) { return FORMAT_WORD[key] || key || ""; },
    // The short form for a chip or a one-line summary. Unknown/NULL returns "" so callers can
    // filter(Boolean) — an intent that was never set must read as absent, never as "social".
    word: function (key) {
      for (var i = 0; i < INTENT_OPTIONS.length; i++) {
        if (INTENT_OPTIONS[i].key === key) return INTENT_OPTIONS[i].label;
      }
      return "";
    },
  };

  // ---- KPI strip --------------------------------------------------------------
  // items: [{value, label}] — value already formatted (string/number).
  function stats(items) {
    var box = el("div", { class: "cf-stats" });
    (items || []).forEach(function (s) {
      box.appendChild(el("div", { class: "cf-stat" }, [
        el("div", { class: "cf-stat-v", text: String(s.value == null ? "—" : s.value) }),
        el("div", { class: "cf-stat-k", text: s.label || "" }),
      ]));
    });
    return box;
  }

  // ---- trend bars (CSS, no chart lib) ----------------------------------------
  // series: [{label, value, title?}]; opts.fmt(value)->string for the bar caption.
  function bars(series, opts) {
    opts = opts || {};
    series = series || [];
    if (!series.length) return el("div", { class: "cf-empty", text: opts.empty || "No history yet." });
    var max = series.reduce(function (m, s) { return Math.max(m, Number(s.value) || 0); }, 0) || 1;
    var box = el("div", { class: "cf-bars" });
    series.forEach(function (s) {
      var n = Number(s.value) || 0;
      box.appendChild(el("div", { class: "cf-bar", title: s.title || (s.label + ": " + n) }, [
        el("div", { class: "cf-bar-val", text: opts.fmt ? opts.fmt(s.value) : String(n) }),
        el("div", { class: "cf-bar-fill", style: "height:" + Math.round(n / max * 100) + "%" }),
        el("div", { class: "cf-bar-lbl", text: s.label }),
      ]));
    });
    return box;
  }

  // ---- statement table (per-client for the coach / per-coach for the client) --
  // rows: [{<nameKey>, lessons, paid_minor, owed_minor, net_minor}]
  // opts: {currency, nameKey='name', nameLabel='Name', empty}
  function statementTable(rows, opts) {
    opts = opts || {};
    rows = rows || [];
    var cur = opts.currency || "ZAR";
    var nameKey = opts.nameKey || "name";
    if (!rows.length) return el("div", { class: "cf-empty", text: opts.empty || "No lessons this month." });
    var t = el("table", { class: "cf-table" }, [
      el("thead", {}, [el("tr", {}, [
        el("th", { text: opts.nameLabel || "Name" }),
        el("th", { class: "num", text: "Lessons" }),
        el("th", { class: "num", text: "Paid" }),
        el("th", { class: "num", text: "Owed" }),
        el("th", { class: "num", text: "Net" }),
      ])]),
    ]);
    var tb = el("tbody");
    rows.forEach(function (r) {
      var tr = el("tr", {}, [
        el("td", { text: r[nameKey] || "—" }),
        el("td", { class: "num", text: String(r.lessons || 0) }),
        el("td", { class: "num", text: money(r.paid_minor, cur) }),
        el("td", { class: "num", text: money(r.owed_minor, cur) }),
        el("td", { class: "num", text: money(r.net_minor, cur) }),
      ]);
      if (opts.onRow) { tr.style.cursor = "pointer"; tr.addEventListener("click", function () { opts.onRow(r); }); }
      tb.appendChild(tr);
    });
    t.appendChild(tb);
    return t;
  }

  // ---- outstanding line items (arrears) with optional actions -----------------
  // items: [{id, gross_minor, starts_at, ...label fields}]
  // opts: {currency, label(it)->title, sub(it)->subtitle, actions:[{label, tone?, onClick(it)}], empty}
  function lineItems(items, opts) {
    opts = opts || {};
    items = items || [];
    var cur = opts.currency || "ZAR";
    var actions = opts.actions || [];
    if (!items.length) return el("div", { class: "cf-empty", text: opts.empty || "Nothing outstanding." });
    var list = el("div", { class: "cf-list" });
    items.forEach(function (it) {
      var title = opts.label ? opts.label(it) : (it.client_name || it.coach_name || "Lesson");
      var written = it.status === "written_off";
      var sub = opts.sub ? opts.sub(it) : (it.starts_at ? UI.fmtDate(it.starts_at) : "");
      // A written-off line stays VISIBLE for transparency — badged, read-only, with its reason.
      if (written && it.note) sub = (sub ? sub + " · " : "") + "Reason: " + it.note;
      var amt = el("span", { class: "cf-chip" + (written ? " cf-chip-muted" : ""),
        text: (written ? "Written off · " : "") + money(it.gross_minor, cur) });
      if (written) amt.style.textDecoration = "line-through";
      var kids = [
        el("div", { class: "cf-item-main" }, [
          el("div", { class: "cf-item-t", text: title }),
          el("div", { class: "cf-item-s", text: sub }),
        ]),
        amt,
      ];
      // Actions only on still-owed lines; a written-off/collected line is immutable.
      if (actions.length && !written) {
        var row = el("div", { class: "cf-row", style: "gap:6px" });
        actions.forEach(function (a) {
          row.appendChild(el("button", {
            class: "cf-btn cf-btn-sm" + (a.tone ? (" cf-btn-" + a.tone) : ""),
            type: "button", text: a.label, onclick: function () { a.onClick(it); },
          }));
        });
        kids.push(row);
      }
      // opts.onClick makes the whole row a tap-through (config, not a fork). Used by the refund
      // queue, which is an INBOX that routes to the transaction record rather than a second place
      // that moves money.
      var tappable = !written && typeof opts.onClick === "function";
      if (tappable) kids.push(el("span", { class: "cf-muted", text: "›" }));
      list.appendChild(el("div", {
        class: "cf-item" + (written ? " cf-item-off" : "") + (tappable ? " cf-item-tap" : ""),
        onclick: tappable ? function () { opts.onClick(it); } : null,
      }, kids));
    });
    return list;
  }

  // ---- pending-requests queue (lesson accept/propose/decline) -----------------
  // opts: {onAccept(it), onPropose(it), onDecline(it), empty}
  function drawer(opts) {
    opts = opts || {};
    var overlay = el("div", { class: "cf-drawer-bg", onclick: function (ev) { if (ev.target === overlay) close(); } });
    function close() {
      if (overlay.parentNode) overlay.parentNode.removeChild(overlay);
      document.removeEventListener("keydown", onKey);
    }
    function onKey(e) { if (e.key === "Escape") close(); }
    var body = el("div", { class: "cf-drawer-body" });
    (opts.sections || []).forEach(function (sec) {
      if (sec.h) body.appendChild(el("h3", { style: "margin:16px 0 8px", text: sec.h }));
      if (sec.rows) {
        var sm = el("div", { class: "cf-summary" });
        sec.rows.forEach(function (r) {
          sm.appendChild(el("div", { class: "cf-summary-row" }, [
            el("span", { class: "cf-summary-k", text: r[0] }),
            el("span", { class: "cf-summary-v", text: r[1] == null ? "—" : String(r[1]) }),
          ]));
        });
        body.appendChild(sm);
      }
      if (sec.node) body.appendChild(sec.node);
    });
    overlay.appendChild(el("div", { class: "cf-drawer" }, [
      el("div", { class: "cf-drawer-head" }, [
        el("div", {}, [
          el("h2", { style: "margin:0;font-size:1.12rem", text: opts.title || "" }),
          opts.subtitle ? el("div", { class: "cf-muted", style: "font-size:.86rem;margin-top:2px", text: opts.subtitle }) : null,
        ].filter(Boolean)),
        el("button", { class: "cf-sheet-x", type: "button", text: "✕", onclick: close, title: "Close" }),
      ]),
      body,
    ]));
    document.body.appendChild(overlay);
    document.addEventListener("keydown", onKey);
    return close;
  }

  // ---- section header with a trailing action/link ----------------------------
  function sectionHead(title, trailing) {
    return el("div", { class: "cf-sec-head" }, [el("h2", { text: title }), trailing || null].filter(Boolean));
  }

  // ---- green greeting ribbon (the shared console header) ----------------------
  // opts: {title, subtitle?, chip?, actions:[{label, tone?, onClick}]}. Mirrors the client Home
  // ribbon (.cf-greet) so the coach + owner consoles carry the SAME header pattern, with the
  // profile-edit actions living right in the ribbon.
  function greetBand(opts) {
    opts = opts || {};
    var left = el("div", {}, [el("h1", { text: opts.title || "" })]);
    if (opts.subtitle) left.appendChild(el("p", { text: opts.subtitle }));
    if (opts.actions && opts.actions.length) {
      var row = el("div", { class: "cf-row", style: "gap:8px;margin-top:10px;flex-wrap:wrap" });
      opts.actions.forEach(function (a) {
        if (!a) return;
        row.appendChild(el("button", {
          class: "cf-btn cf-btn-sm" + (a.tone ? (" cf-btn-" + a.tone) : ""),
          type: "button", text: a.label, onclick: function () { if (a.onClick) a.onClick(); },
        }));
      });
      left.appendChild(row);
    }
    var kids = [left];
    if (opts.chip) kids.push(el("span", { class: "cf-greet-plan", text: opts.chip }));
    return el("div", { class: "cf-greet" }, kids);
  }

  // ---- transaction log / activity feed ---------------------------------------
  // entries: [{at, kind, title, detail, amount_minor, currency, direction('in'|'out'|'neutral')}]
  // One chronological, transparent "what happened" list shared by client / coach / owner.
  // One chronological "what happened" list shared by client / coach / owner. Each row is the SAME
  // window.UI.logRow the transaction RECORD uses — one implementation (FRONTEND-STANDARDISATION #7).
  function activityFeed(entries, opts) {
    opts = opts || {};
    entries = entries || [];
    if (!entries.length) return el("div", { class: "cf-empty", text: opts.empty || "No activity yet." });
    var list = el("div", { class: "cf-list cf-act" });
    entries.forEach(function (e) { list.appendChild(window.UI.logRow(e)); });
    return list;
  }

  // ---- activity + spend blocks (ONE renderer, shared: client Home modules + Client 360 rollup) ----
  // Fed by billing.me.activity_summary. Home passes onOpen/onSettle (tappable → Client 360); the
  // record renders them read-only at the top of the 360. cf-* styled, no emoji. (Golden rule.)
  var MON = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"];
  function monthLabel(ym) {
    if (!ym || String(ym).length < 7) return ym || "";
    var m = parseInt(String(ym).slice(5, 7), 10);
    return (MON[m - 1] || "") + " " + String(ym).slice(0, 4);
  }
  function fmtDur(mins) {
    mins = Math.round(mins || 0); var h = Math.floor(mins / 60), m = mins % 60;
    if (!mins) return "0m";
    return (h ? h + "h" : "") + (m ? (h ? " " : "") + m + "m" : "");
  }
  var SVC_FILL = { lesson: "#1F5BAB", court: "var(--green,#0E7A47)", class: "var(--lime-700,#5B7A12)" };

  // Stacked weekly bars (SVG, no chart lib) — sessions per week, coloured by service type. Shows
  // EVERY week of the month (>=4 slots) with headroom, so a single active week reads as a normal bar
  // among empty ones — not one giant slab.
  function weekChart(byWeek) {
    byWeek = byWeek || [];
    var maxW = byWeek.reduce(function (m, w) { return Math.max(m, w.week || 0); }, 0);
    var nWeeks = Math.max(4, maxW), map = {};
    byWeek.forEach(function (w) { map[w.week] = w; });
    var weeks = [];
    for (var i = 1; i <= nWeeks; i++) weeks.push(map[i] || { week: i, lesson: 0, court: 0, class: 0 });
    var W = 340, H = 120, pad = 16, base = H - 20, top = 14;
    var max = weeks.reduce(function (mx, w) { return Math.max(mx, (w.lesson || 0) + (w.court || 0) + (w["class"] || 0)); }, 0) || 1;
    var slot = (W - pad * 2) / weeks.length, bw = Math.min(38, slot * 0.5);
    var s = ["<svg viewBox='0 0 " + W + " " + H + "' role='img' aria-label='Sessions per week by type'>"];
    s.push("<line x1='0' y1='" + base + "' x2='" + W + "' y2='" + base + "' stroke='var(--border,#E4EBE5)'/>");
    weeks.forEach(function (w, i) {
      var cx = pad + slot * i + slot / 2, x = cx - bw / 2, y = base;
      ["court", "lesson", "class"].forEach(function (k) {
        var v = w[k] || 0; if (!v) return;
        var h = v / max * (base - top); y -= h;
        s.push("<rect x='" + x.toFixed(1) + "' y='" + y.toFixed(1) + "' width='" + bw.toFixed(1) + "' height='" + h.toFixed(1) + "' rx='4' fill='" + SVC_FILL[k] + "'/>");
      });
      s.push("<text x='" + cx.toFixed(1) + "' y='" + (H - 3) + "' text-anchor='middle' fill='var(--dim,#95A69C)' font-size='11' font-weight='600'>Wk " + (w.week || i + 1) + "</text>");
    });
    s.push("</svg>");
    var box = el("div", { class: "cf-chart" }); box.innerHTML = s.join(""); return box;
  }

  function _moduleCard(eyebrow, month, bodyNode, drill) {
    var card = el("div", { class: "cf-mod" + (drill ? " cf-mod-tap" : "") });
    card.appendChild(el("div", { class: "cf-mod-h" }, [
      el("span", { class: "cf-eyebrow", text: eyebrow }),
      month ? el("span", { class: "cf-muted num", style: "font-size:.82rem;font-weight:600", text: monthLabel(month) }) : null,
    ].filter(Boolean)));
    card.appendChild(bodyNode);
    if (drill) {
      card.appendChild(el("div", { class: "cf-drill" }, [el("span", { text: drill.label }), el("span", { class: "cf-drill-a", text: "›" })]));
      card.addEventListener("click", drill.onOpen);
    }
    return card;
  }

  function activityBlock(a, opts) {
    opts = opts || {}; a = a || {}; var c = a.counts || {};
    function metric(v, label, kind) {
      return el("div", { class: "cf-metric " + kind }, [
        el("div", { class: "cf-metric-v num", text: String(v || 0) }),
        el("div", { class: "cf-metric-k", text: label }),
      ]);
    }
    var body = el("div", { class: "cf-mod-b" }, [
      el("div", { class: "cf-metrics" }, [metric(c.lesson, "Lessons", "lesson"), metric(c.court, "Court", "court"), metric(c["class"], "Classes", "class")]),
    ]);
    if (a.minutes) body.appendChild(el("div", { class: "cf-totline" }, [
      el("span", { class: "cf-totline-v num", text: fmtDur(a.minutes) }),
      el("span", { class: "cf-muted", style: "font-size:.88rem", text: "on court · " + (c.total || 0) + " session" + (c.total === 1 ? "" : "s") }),
    ]));
    if ((a.by_week || []).length && !opts.noChart) body.appendChild(weekChart(a.by_week));
    return _moduleCard("Activity", a.month, body, opts.onOpen ? { label: "View all activity", onOpen: opts.onOpen } : null);
  }

  function spendBlock(a, opts) {
    opts = opts || {}; a = a || {}; var cur = a.currency || "ZAR";
    var svc = a.by_service || [], billed = a.billed_minor || 0, paid = a.paid_minor || 0, owe = a.outstanding_minor || 0;
    var body = el("div", { class: "cf-mod-b" });
    body.appendChild(el("div", { style: "display:flex;align-items:baseline;gap:8px" }, [
      el("span", { class: "num", style: "font-size:1.55rem;font-weight:800", text: money(billed, cur) }),
      el("span", { class: "cf-muted", style: "font-size:.9rem", text: "billed" }),
    ]));
    if (svc.length && billed > 0) {
      var seg = el("div", { class: "cf-segbar" });
      svc.forEach(function (x) { if (x.billed_minor > 0) seg.appendChild(el("div", { class: "cf-seg " + x.key, style: "width:" + Math.max(2, Math.round(x.billed_minor / billed * 100)) + "%" })); });
      body.appendChild(seg);
      var leg = el("div", { class: "cf-legend" });
      svc.forEach(function (x) {
        leg.appendChild(el("div", { class: "cf-lrow" }, [
          el("span", { class: "cf-swatch " + x.key }), el("span", { text: x.label }),
          el("span", { class: "cf-lct", text: "· " + x.count }), el("span", { class: "cf-lamt num", text: money(x.billed_minor, cur) }),
        ]));
      });
      body.appendChild(leg);
    }
    // opts.noPaybar: hide the paid/outstanding split (used on the Client 360, where the reconciling
    // CRMUI.statementFold below is the authoritative money summary — avoids two different "paid" figures).
    if (!opts.noPaybar) {
      body.appendChild(el("div", { class: "cf-paybar" }, [
        el("div", { class: "cf-paycell" }, [el("div", { class: "cf-payk", text: "Paid" }), el("div", { class: "cf-payv num", text: money(paid, cur) })]),
        el("div", { class: "cf-paycell " + (owe > 0 ? "owe-bad" : "owe-ok") }, [el("div", { class: "cf-payk", text: "Outstanding" }), el("div", { class: "cf-payv num", text: money(owe, cur) })]),
      ]));
      // Clarify where the rest went when billed > paid + outstanding (refunds / write-offs / cancellations)
      // — otherwise "billed R1380 · paid R0 · nothing outstanding" reads as a puzzle.
      var reversed = Math.max(0, billed - paid - owe);
      if (reversed > 0) body.appendChild(el("div", { class: "cf-muted", style: "margin-top:9px;font-size:.82rem", text: money(reversed, cur) + " refunded or written off this month" }));
      if (owe > 0 && opts.onSettle) {
        var b = el("button", { class: "cf-settle", text: "Settle " + money(owe, cur) + " now" });
        b.addEventListener("click", function (e) { e.stopPropagation(); opts.onSettle(); });
        body.appendChild(b);
      } else if (billed > 0) {
        body.appendChild(el("div", { class: "cf-settled", text: "All settled — nothing outstanding." }));
      }
    }
    return _moduleCard("Billing", a.month, body, opts.onOpen ? { label: "View statement & history", onOpen: opts.onOpen } : null);
  }

  // ---- money summary band (the reconciling triad, shared coach + owner) -------
  // The ONE money-at-a-glance for a month: Billed → Collected → Outstanding, then a config-driven
  // breakdown line (coach: you keep / club commission / rent; owner: club keeps / coach payouts due).
  // Golden rule: ONE presenter, role differences are the cfg passed in. Caller wraps it in a card().
  //   cfg: {currency, month:'YYYY-MM', billed_minor, collected_minor, outstanding_minor,
  //         breakdown:[{label, value_minor, tone?('bad'|'good'), sub?}], footnote?}
  function moneySummary(cfg) {
    cfg = cfg || {};
    var cur = cfg.currency || "ZAR";
    var billed = cfg.billed_minor || 0, coll = cfg.collected_minor || 0, out = cfg.outstanding_minor || 0;
    var wrap = el("div", { class: "cf-moneysum" });
    if (cfg.month) wrap.appendChild(el("div", { class: "cf-muted", style: "font-size:.8rem;font-weight:600;text-transform:uppercase;letter-spacing:.04em;margin-bottom:8px", text: "This month · " + monthLabel(cfg.month) }));
    // The triad — three cells; Outstanding tinted when there's money still owed.
    function cell(label, val, cls) {
      return el("div", { class: "cf-paycell " + (cls || "") }, [
        el("div", { class: "cf-payk", text: label }),
        el("div", { class: "cf-payv num", text: money(val, cur) }),
      ]);
    }
    wrap.appendChild(el("div", { class: "cf-paybar" }, [
      cell("Billed", billed, ""),
      cell("Collected", coll, "owe-ok"),
      cell("Outstanding", out, out > 0 ? "owe-bad" : ""),
    ]));
    // Breakdown line (label … amount), each on its own row.
    var rows = (cfg.breakdown || []).filter(Boolean);
    if (rows.length) {
      var box = el("div", { style: "margin-top:12px;border-top:1px solid var(--border);padding-top:10px" });
      rows.forEach(function (r) {
        box.appendChild(el("div", { class: "cf-row", style: "justify-content:space-between;align-items:baseline;margin:5px 0" }, [
          el("div", {}, [
            el("span", { class: (r.tone === "bad" ? "" : "cf-muted"), style: "font-size:.9rem", text: r.label }),
            r.sub ? el("span", { class: "cf-muted", style: "font-size:.78rem;margin-left:6px", text: r.sub }) : null,
          ].filter(Boolean)),
          el("span", { class: "num", style: "font-weight:700" + (r.tone === "bad" ? ";color:var(--danger)" : (r.tone === "good" ? ";color:var(--success)" : "")), text: money(r.value_minor || 0, cur) }),
        ]));
      });
      wrap.appendChild(box);
    }
    if (cfg.footnote) wrap.appendChild(el("div", { class: "cf-muted", style: "margin-top:8px;font-size:.82rem", text: cfg.footnote }));
    return wrap;
  }

  // ---- statement fold (the money as an OUTCOME of bookings) -------------------
  // The owner's model, ONE presenter (shared coach → admin → client later): a booking/statement folds
  //   Billed − Discount − Written-off = Invoiced ;  Invoiced = Paid + Outstanding
  // so it ALWAYS reconciles. Caller wraps it in a card().
  //   cfg: {currency, month?, totals:{billed_minor,discount_minor,written_off_minor,invoiced_minor,
  //         paid_minor,outstanding_minor,refunded_minor?}, extra:[{label,value_minor,tone?,sub?}], compact?}
  function statementFold(cfg) {
    cfg = cfg || {};
    var cur = cfg.currency || "ZAR", t = cfg.totals || {};
    var wrap = el("div", { class: "cf-fold" });
    if (cfg.month) wrap.appendChild(el("div", { class: "cf-muted", style: "font-size:.8rem;font-weight:600;text-transform:uppercase;letter-spacing:.04em;margin-bottom:8px", text: "This month · " + monthLabel(cfg.month) }));
    function line(label, val, opt) {
      opt = opt || {};
      return el("div", { class: "cf-row", style: "justify-content:space-between;align-items:baseline;margin:" + (opt.tight ? "3px" : "5px") + " 0" }, [
        el("span", { class: opt.strong ? "" : "cf-muted", style: "font-size:" + (opt.strong ? ".95rem;font-weight:700" : ".9rem"), text: label }),
        el("span", { class: "num", style: "font-weight:" + (opt.strong ? "800" : "600") + (opt.tone === "bad" ? ";color:var(--danger)" : ""), text: (opt.minus ? "− " : "") + money(val || 0, cur) }),
      ]);
    }
    wrap.appendChild(line("Billed", t.billed_minor, {}));
    if ((t.discount_minor || 0) > 0) wrap.appendChild(line("Discount", t.discount_minor, { minus: true, tight: true }));
    if ((t.written_off_minor || 0) > 0) wrap.appendChild(line("Written off", t.written_off_minor, { minus: true, tight: true }));
    wrap.appendChild(el("div", { style: "border-top:1px solid var(--border);margin:6px 0 2px" }));
    wrap.appendChild(line("Invoiced", t.invoiced_minor, { strong: true }));
    // Paid vs Outstanding split.
    var out = t.outstanding_minor || 0;
    wrap.appendChild(el("div", { class: "cf-paybar", style: "margin-top:10px" }, [
      el("div", { class: "cf-paycell owe-ok" }, [el("div", { class: "cf-payk", text: "Paid" }), el("div", { class: "cf-payv num", text: money(t.paid_minor, cur) })]),
      el("div", { class: "cf-paycell " + (out > 0 ? "owe-bad" : "") }, [el("div", { class: "cf-payk", text: "Outstanding" }), el("div", { class: "cf-payv num", text: money(out, cur) })]),
    ]));
    if ((t.refunded_minor || 0) > 0) wrap.appendChild(el("div", { class: "cf-muted", style: "margin-top:8px;font-size:.82rem", text: money(t.refunded_minor, cur) + " refunded this month" }));
    var extra = (cfg.extra || []).filter(Boolean);
    if (extra.length) {
      var box = el("div", { style: "margin-top:12px;border-top:1px solid var(--border);padding-top:10px" });
      extra.forEach(function (r) {
        box.appendChild(el("div", { class: "cf-row", style: "justify-content:space-between;align-items:baseline;margin:5px 0" }, [
          el("div", {}, [
            el("span", { class: (r.tone === "bad" ? "" : "cf-muted"), style: "font-size:.9rem", text: r.label }),
            r.sub ? el("span", { class: "cf-muted", style: "font-size:.78rem;margin-left:6px", text: r.sub }) : null,
          ].filter(Boolean)),
          el("span", { class: "num", style: "font-weight:700" + (r.tone === "bad" ? ";color:var(--danger)" : (r.tone === "good" ? ";color:var(--success)" : "")), text: money(r.value_minor || 0, cur) }),
        ]));
      });
      wrap.appendChild(box);
    }
    return wrap;
  }

  // ---- the ONE "new client" modal (admin + coach — golden rule: one component) ---------------
  // Separate first name + surname (so the datastore writes back correctly, not a name-split), a valid
  // email (identity + receipts/pay-links), and a country-code cell (+27 SA default). Config:
  //   { onCreate(body)->Promise, onDone(res)? }  — body = {first_name, surname, email, phone}
  var DIAL_CODES = [["+27", "🇿🇦 +27"], ["+44", "🇬🇧 +44"], ["+1", "🇺🇸/🇨🇦 +1"], ["+61", "🇦🇺 +61"],
    ["+91", "🇮🇳 +91"], ["+971", "🇦🇪 +971"], ["+263", "🇿🇼 +263"], ["+267", "🇧🇼 +267"],
    ["+264", "🇳🇦 +264"], ["+258", "🇲🇿 +258"], ["+260", "🇿🇲 +260"], ["+234", "🇳🇬 +234"], ["+353", "🇮🇪 +353"]];
  function createClientModal(cfg) {
    cfg = cfg || {};
    var m = UI.modal("New client", { lg: true });
    var first = el("input", { class: "cf-input", placeholder: "First name" });
    var surname = el("input", { class: "cf-input", placeholder: "Surname" });
    var email = el("input", { class: "cf-input", type: "email", placeholder: "name@example.com" });
    var cc = el("select", { class: "cf-select", style: "max-width:130px" });
    DIAL_CODES.forEach(function (d) { cc.appendChild(el("option", { value: d[0], text: d[1], selected: d[0] === "+27" ? "selected" : null })); });
    var ph = el("input", { class: "cf-input", type: "tel", placeholder: "83 123 4567", style: "flex:1" });
    m.body.appendChild(el("p", { class: "cf-muted", style: "margin:0 0 10px;font-size:.85rem", text: "First name, surname and a valid email are required — the email links them to their login and delivers receipts / pay links. Issue their membership on the next screen." }));
    m.body.appendChild(el("div", { class: "cf-field" }, [el("label", { text: "First name" }), first]));
    m.body.appendChild(el("div", { class: "cf-field" }, [el("label", { text: "Surname" }), surname]));
    m.body.appendChild(el("div", { class: "cf-field" }, [el("label", { text: "Email" }), email]));
    m.body.appendChild(el("div", { class: "cf-field" }, [el("label", { text: "Cell (optional)" }), el("div", { class: "cf-row", style: "gap:6px;align-items:center" }, [cc, ph])]));
    var btn = el("button", { class: "cf-btn cf-btn-primary", text: "Create client" });
    m.body.appendChild(el("div", { class: "cf-row", style: "justify-content:flex-end;gap:8px;margin-top:12px" }, [el("button", { class: "cf-btn", text: "Cancel", onclick: m.close }), btn]));
    btn.addEventListener("click", function () {
      var fn = first.value.trim(), sn = surname.value.trim(), em = email.value.trim();
      if (!fn || !sn) { UI.toast("First name and surname are required.", "warn"); return; }
      if (!/^[^@\s]+@[^@\s]+\.[^@\s]+$/.test(em)) { UI.toast("Enter a valid email address.", "warn"); return; }
      var phone = ph.value.trim() ? (cc.value + " " + ph.value.trim()) : null;
      btn.disabled = true;
      Promise.resolve(cfg.onCreate({ first_name: fn, surname: sn, email: em, phone: phone })).then(
        function (res) { UI.toast((res && res.created === false) ? "Client already existed — opening their record." : "Client created.", "info"); m.close(); if (cfg.onDone) cfg.onDone(res); },
        function (e) { btn.disabled = false; UI.toast(UI.errMsg(e), "error"); });
    });
  }

  // Add a fellow player to an EXISTING semi-private lesson (squad confirmations land late). ONE modal,
  // shared by the coach/admin/client event stories. Role diff is config, not a fork:
  //   cfg.onSubmit(payload) -> Promise  where payload = {user_id} (picked) or {email} (typed)
  //   cfg.searchFn(q)       -> Promise<{results:[{user_id,name,kind,email?,guardian_name?}]}>  (staff)
  //   cfg.onDone(res)       -> refresh the story
  // Staff pass searchFn → live name search over members + a parent's KIDS (dependents). Without it
  // (client), the modal is the email box only. A parent picking their own child is handled server-side
  // (a dependent's bill rolls up to the guardian).
  function addLessonPlayerModal(cfg) {
    cfg = cfg || {};
    var m = UI.modal("Add a player", {});
    m.body.appendChild(el("p", { class: "cf-muted", style: "margin:0 0 10px;font-size:.85rem",
      text: "Add another client to this semi-private lesson — they get their OWN bill at the lesson price. "
          + (cfg.searchFn ? "Search by name (a parent's children appear too), or type a member email." : "Enter their member email.") }));

    var exclude = {};
    (cfg.excludeIds || []).forEach(function (x) { if (x) exclude[String(x)] = 1; });
    function submit(payload, label) {
      Promise.resolve(cfg.onSubmit(payload, label)).then(
        function (res) {
          if (cfg.toast !== false) {
            UI.toast(cfg.toast || ((label ? label + " added" : "Player added") + " — billed their own bill."), "info");
          }
          m.close(); if (cfg.onDone) cfg.onDone(res);
        },
        function (e) { UI.toast(UI.errMsg(e), "error"); });
    }

    if (cfg.searchFn) {
      var q = el("input", { class: "cf-input", placeholder: "Search name or email…" });
      var results = el("div", { class: "cf-list", style: "margin:8px 0;max-height:260px;overflow:auto" });
      m.body.appendChild(el("div", { class: "cf-field" }, [el("label", { text: "Find a member or child" }), q]));
      m.body.appendChild(results);
      var timer = null, token = 0;
      // cfg.minChars: 0 lists everything at once (a parent's own few children); staff search stays at 2.
      var minChars = (cfg.minChars == null) ? 2 : cfg.minChars;
      function runSearch() {
        var term = q.value.trim(); var mine = ++token;
        if (term.length < minChars) { UI.clear(results); return; }
        Promise.resolve(cfg.searchFn(term)).then(function (r) {
          if (mine !== token) return;   // a newer keystroke won
          UI.clear(results);
          var rows = ((r && r.results) || []).filter(function (it) { return !exclude[String(it.user_id)]; });
          if (!rows.length) { results.appendChild(el("div", { class: "cf-empty", text: "No match." })); return; }
          rows.forEach(function (it) {
            var sub = it.kind === "dependent" ? ("Child of " + (it.guardian_name || "a member")) : (it.email || "Member");
            var row = el("button", { class: "cf-item", style: "width:100%;text-align:left;cursor:pointer;border:0;background:none" }, [
              el("div", { class: "cf-item-main" }, [
                el("div", { class: "cf-item-t", text: it.name }),
                el("div", { class: "cf-item-s", text: sub }),
              ]),
              it.kind === "dependent" ? el("span", { class: "cf-chip", text: "child" }) : null,
            ].filter(Boolean));
            row.addEventListener("click", function () { submit({ user_id: it.user_id }, it.name); });
            results.appendChild(row);
          });
        }, function () { if (mine === token) { UI.clear(results); } });
      }
      q.addEventListener("input", function () { clearTimeout(timer); timer = setTimeout(runSearch, 220); });
      if (minChars === 0) runSearch();
    }

    // Always offer a direct email fallback (add a member by email, no search needed).
    var email = el("input", { class: "cf-input", type: "email", placeholder: "player@example.com" });
    var btn = el("button", { class: "cf-btn cf-btn-primary", text: "Add by email" });
    m.body.appendChild(el("div", { class: "cf-field", style: "margin-top:6px" }, [el("label", { text: "…or add a member by email" }), email]));
    m.body.appendChild(el("div", { class: "cf-row", style: "justify-content:flex-end;gap:8px;margin-top:12px" },
      [el("button", { class: "cf-btn", text: "Cancel", onclick: m.close }), btn]));
    btn.addEventListener("click", function () {
      var em = email.value.trim();
      if (!/^[^@\s]+@[^@\s]+\.[^@\s]+$/.test(em)) { UI.toast("Enter a valid member email.", "warn"); return; }
      submit({ email: em });
    });
  }

  // THE one reschedule UI, shared by client · coach · admin · home (GOLDEN RULE: one widget per
  // capability, role differences are CONFIG). It replaced four near-identical forks that had drifted
  // apart — and none of which could move a court, which is what clients and coaches kept asking for.
  //
  // cfg: {booking, onDone, canChangeCourt (default true), loadCourts (-> Promise<[{id,name,kind}]>),
  //       scope ('this'), title, submit (override the API call)}
  // A court booking sits ON its court (resource_id); a lesson sits on the COACH and its auto-held
  // court moves with it — the server works that out, so the picker just sends court_resource_id.
  // Leaving the court on "Keep current" sends nothing, preserving today's exact behaviour.
  function rescheduleModal(cfg) {
    cfg = cfg || {};
    var b = cfg.booking || {};
    var m = UI.modal(cfg.title || "Reschedule", {});
    // Court picker: explicit config always wins; the default stays type-based. A class ENROLMENT
    // can't move a court (the seat isn't the court), but a class SESSION reschedule can — so the
    // class-management screen passes canChangeCourt:true rather than forking this widget.
    var canCourt = (cfg.canChangeCourt != null) ? !!cfg.canChangeCourt : (b.booking_type !== "class");

    function toLocal(iso) {
      if (!iso) return "";
      var d = new Date(iso);
      return new Date(d.getTime() - d.getTimezoneOffset() * 60000).toISOString().slice(0, 16);
    }
    var when = el("input", { class: "cf-input", type: "datetime-local", value: toLocal(b.starts_at) });
    var mins = parseInt(b.duration_minutes, 10);
    if (!mins && b.starts_at && b.ends_at) {
      mins = Math.round((new Date(b.ends_at) - new Date(b.starts_at)) / 60000);
    }
    mins = mins || 60;
    var dur = el("select", { class: "cf-input" });
    function setDurations(list) {
      UI.clear(dur);
      list.forEach(function (d) { dur.appendChild(el("option", { value: String(d), text: d + " min" })); });
      dur.value = String(mins);
    }
    setDurations([mins]);              // sensible default while the configured list loads
    // BOOKING-VALIDATION PRINCIPLE: offer the service's CONFIGURED, priced durations — never a
    // hardcoded list (a hardcoded one let a member move onto a length that has no price row).
    // The booking's own duration always stays selectable; any failure just keeps it.
    if (b.booking_type) {
      Promise.resolve(
        (cfg.loadDurations || function (kind) {
          return window.TFAuth.apiJSON("/api/diary/durations?kind=" + encodeURIComponent(kind));
        })(b.booking_type)
      ).then(function (r) {
        var list = ((r && r.durations) || []).map(function (x) { return x.duration_minutes; }).filter(Boolean);
        if (list.indexOf(mins) === -1) list.push(mins);
        list.sort(function (a, c) { return a - c; });
        if (list.length) setDurations(list);
      }, function () { /* keep the current duration */ });
    }
    m.body.appendChild(el("div", { class: "cf-field" }, [el("label", { text: "New time" }), when]));
    m.body.appendChild(el("div", { class: "cf-field" }, [el("label", { text: "Duration" }), dur]));

    var court = null;
    if (canCourt) {
      court = el("select", { class: "cf-input" }, [
        el("option", { value: "", text: "Keep current court" })]);
      m.body.appendChild(el("div", { class: "cf-field" }, [el("label", { text: "Court" }), court]));
      var load = cfg.loadCourts || function () { return window.API.resources(); };
      Promise.resolve(load()).then(function (r) {
        var all = ((r && r.resources) || r || []).filter(function (x) {
          return x.kind === "court" && x.is_active !== false;
        });
        var cur = b.court_resource_id || (b.booking_type === "court" ? b.resource_id : null);
        // ONLY OFFER SERVER-VALID MOVES. A COURT booking is priced by its court SERVICE, so the
        // server refuses a cross-service move (COURT_SERVICE_CHANGED) — offering Clay next to
        // Hardcourt would just produce an error the member can't act on. Filter to the booking's own
        // service. A LESSON is priced by its lesson service, so its held court may move anywhere.
        var courts = all;
        if (b.booking_type === "court" && cur) {
          var mine = all.filter(function (c) { return String(c.id) === String(cur); })[0];
          var svc = mine && mine.product_id;
          if (svc) {
            courts = all.filter(function (c) { return String(c.product_id || "") === String(svc); });
          }
        }
        courts.forEach(function (c) {
          court.appendChild(el("option", { value: c.id, text: c.name }));
        });
        // Pre-select the court it's on now, so the picker reads as "where it is" not "blank".
        if (cur) court.value = String(cur);
      }, function () { /* courts unavailable → the "keep current" default still works */ });
    }

    var go = el("button", { class: "cf-btn cf-btn-primary", text: "Reschedule" });
    m.body.appendChild(el("div", { class: "cf-row", style: "justify-content:flex-end;gap:8px;margin-top:12px" },
      [el("button", { class: "cf-btn", text: "Cancel", onclick: m.close }), go]));
    go.addEventListener("click", function () {
      if (!when.value) { UI.toast("Pick a time.", "warn"); return; }
      var st = new Date(when.value);
      var en = new Date(st.getTime() + parseInt(dur.value, 10) * 60000);
      var body = { starts_at: st.toISOString(), ends_at: en.toISOString(), scope: cfg.scope || "this" };
      // Only send a court when one was actually chosen AND it differs from the current one — an
      // unchanged pick must not trip the server's "is that court free?" check against itself.
      var curCourt = b.court_resource_id || (b.booking_type === "court" ? b.resource_id : null);
      if (court && court.value && String(court.value) !== String(curCourt || "")) {
        body.court_resource_id = court.value;
      }
      go.disabled = true;
      var call = cfg.submit ? cfg.submit(body) : window.API.rescheduleBooking(b.id, body);
      Promise.resolve(call).then(function (res) {
        UI.toast("Rescheduled.", "info"); m.close(); if (cfg.onDone) cfg.onDone(res);
      }, function (e) { go.disabled = false; UI.toast(UI.errMsg(e), "error"); });
    });
    return m;
  }

  // THE one invoice row — the client record's "Invoices" card AND the Money → Invoices receipting
  // queue. Differences are config, never a second render:
  //   opts.currency          fallback currency
  //   opts.actBtn(key, iv, {label, tone}) -> a button, or null when that action isn't allowed here
  //   opts.showClient        lead with WHOSE invoice it is (the club-wide list); off on a client's own
  //   opts.onClient(iv)      tap the row's text -> that client's record
  var INVOICE_CHIP = { "Paid": "confirmed", "Unpaid": "held", "Partially paid": "held", "Void": "" };
  function invoiceRow(iv, opts) {
    opts = opts || {};
    var c = iv.currency || opts.currency;
    var actBtn = opts.actBtn || function () { return null; };
    var actions = el("div", { class: "cf-row", style: "gap:6px;align-items:center;flex-wrap:wrap;justify-content:flex-end" }, [
      el("span", { style: "font-weight:700", text: money(iv.total_minor, c) }),
      el("button", { class: "cf-btn cf-btn-sm cf-btn-ghost", type: "button", text: "PDF",
        onclick: function (ev) { ev.stopPropagation(); UI.openAuthedFile("/api/billing/invoice/" + iv.invoice_id + "/pdf", (iv.number || "invoice") + ".pdf"); } }),
    ]);
    function add(key, o) { var b = actBtn(key, iv, o); if (b) { b.addEventListener("click", function (ev) { ev.stopPropagation(); }); actions.appendChild(b); } }
    if (iv.doc_status !== "void" && iv.outstanding_minor > 0) add("invoice_mark_paid", { label: "Mark paid" });
    if (iv.doc_status !== "void") {
      // "Void" cancels the invoice AND its charges. The keep-charges variant sits beside it for the
      // re-issue case, so one word never has to mean two things.
      add("invoice_void", { label: "Void", tone: "danger" });
      add("invoice_void_keep_charges", { label: "Void, keep charges", tone: "ghost" });
    }
    // Lead with the MONTH IT BILLS. An invoice is issued on the 1st of the month after, so the bare
    // issue date reads as the wrong month (August's invoice is dated 1 September).
    var issued = iv.issued_at ? UI.fmtDate(iv.issued_at) : "";
    var period = /^\d{4}-\d{2}$/.test(iv.period_label || "") ? monthLabel(iv.period_label) : "";
    if (period && issued) issued = "issued " + issued;
    var sub = [opts.showClient ? (iv.number || "Invoice") : "", period, issued,
               iv.outstanding_minor > 0 ? money(iv.outstanding_minor, c) + " due" : "",
               (iv.coaches && iv.coaches.length) ? "with " + iv.coaches.join(", ") : "",
               iv.kind === "statement" ? "statement" : ""].filter(Boolean).join(" · ");
    var main = el("div", { class: "cf-item-main" }, [
      el("div", { class: "cf-item-t", text: opts.showClient ? (iv.client_name || "Client") : (iv.number || "Invoice") }),
      el("div", { class: "cf-item-s", text: sub }),
    ]);
    var row = el("div", { class: "cf-item" + (opts.onClient ? " cf-item-tap" : "") }, [
      el("span", { class: "cf-chip " + (INVOICE_CHIP[iv.status_label] || ""), text: iv.status_label }),
      main, actions,
    ]);
    if (opts.onClient) row.addEventListener("click", function () { opts.onClient(iv); });
    return row;
  }

  // THE charge fixes — one definition for every app that shows a lesson's charges (admin + coach).
  // The same endpoints serve both: the server lets a coach act only on his own lesson / class / pack.
  function chargeActions() {
    function post(orderId, verb, body) {
      return window.TFAuth.apiJSON("/api/admin/orders/" + encodeURIComponent(orderId) + "/" + verb, { method: "POST", body: body || {} });
    }
    return {
      pay_from_pack: { done: "Paid from the pack — one session used.",
        confirm: "Take this lesson off the client's pack? One session comes off the pack and the charge is cleared.",
        run: function (c) { return post(c.order_id, "pay-from-pack"); } },
      discount: { done: "Discounted.", run: function (c) {
        var v = window.prompt("New amount for this charge (e.g. 250.00):", ((c.amount_minor || 0) / 100).toFixed(2));
        if (v === null) return false;
        var f = parseFloat(v);
        if (isNaN(f) || f < 0) { UI.toast("Enter a valid amount.", "warn"); return false; }
        var why = window.prompt("Reason (kept on the record):", "") ;
        if (why === null) return false;
        return post(c.order_id, "discount", { new_amount_minor: Math.round(f * 100), reason: why.trim() || "Coach adjustment" });
      } },
      void: { done: "Charge removed.", confirm: "Remove this charge? It was raised in error and drops off the client's account and invoice.",
        run: function (c) { return post(c.order_id, "void", { write_off: false }); } },
      write_off: { done: "Written off.", confirm: "Write off this charge? The client owes nothing and no money is collected.",
        run: function (c) { return post(c.order_id, "void", { write_off: true }); } },
    };
  }

  window.CRMUI = {
    chargeActions: chargeActions,
    money: money,
    invoiceRow: invoiceRow,
    rescheduleModal: rescheduleModal,
    stats: stats,
    moneySummary: moneySummary,
    statementFold: statementFold,
    createClientModal: createClientModal,
    addLessonPlayerModal: addLessonPlayerModal,
    bars: bars,
    weekChart: weekChart,
    activityBlock: activityBlock,
    spendBlock: spendBlock,
    monthLabel: monthLabel,
    statementTable: statementTable,
    lineItems: lineItems,
    drawer: drawer,
    sectionHead: sectionHead,
    activityFeed: activityFeed,
    greetBand: greetBand,
  };
})();

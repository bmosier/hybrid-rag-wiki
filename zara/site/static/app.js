// zarathustra wiki. One file, no framework, no inline scripts (the CSP allows 'self' only).
// Everything interpolated into the page goes through esc() or textContent.
(function () {
  "use strict";
  var $ = function (s, r) { return (r || document).querySelector(s); };
  var $$ = function (s, r) { return Array.prototype.slice.call((r || document).querySelectorAll(s)); };
  function esc(s) {
    return String(s == null ? "" : s).replace(/[&<>"']/g, function (c) {
      return { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c];
    });
  }
  function marks(s) { return esc(s).replace(/«/g, "<mark>").replace(/»/g, "</mark>"); }
  var STATE = { "retired": "retired", "never-built": "never built", "resolved": "resolved", "planned": "planned",
    "built-not-deployed": "built, not deployed", "disarmed": "disarmed", "stopped": "stopped" };
  function badge(cls, label, title) {
    return '<span class="badge ' + esc(cls) + '"' + (title ? ' title="' + esc(title) + '"' : "") + ">" + esc(label) + "</span>";
  }
  function badges(r) {
    var out = "";
    if (r.subject_state && r.subject_state !== "live") out += badge("s-" + r.subject_state, STATE[r.subject_state] || r.subject_state);
    if (r.doc_state && r.doc_state !== "current") out += " " + badge("d-" + r.doc_state, r.doc_state, r.state_why);
    if (r.meta) out += " " + badge("meta", "meta", "about the corpus itself; never used to answer");
    return out;
  }

  // --- menu, tables --------------------------------------------------------------
  var toggle = $("#menu-toggle");
  if (toggle) toggle.addEventListener("click", function () {
    var open = document.body.classList.toggle("nav-open");
    toggle.setAttribute("aria-expanded", open ? "true" : "false");
  });
  $$("table.sortable").forEach(function (table) {
    $$("th", table).forEach(function (th, idx) {
      th.addEventListener("click", function () {
        var asc = !th.classList.contains("sorted-asc");
        $$("th", table).forEach(function (h) { h.classList.remove("sorted-asc", "sorted-desc"); });
        th.classList.add(asc ? "sorted-asc" : "sorted-desc");
        var body = table.tBodies[0];
        var rows = Array.prototype.slice.call(body.rows);
        rows.sort(function (a, b) {
          var x = (a.cells[idx] || {}).textContent || "", y = (b.cells[idx] || {}).textContent || "";
          var nx = parseFloat(x), ny = parseFloat(y);
          var c = (!isNaN(nx) && !isNaN(ny)) ? nx - ny : x.localeCompare(y, undefined, { numeric: true });
          return asc ? c : -c;
        });
        rows.forEach(function (r) { body.appendChild(r); });
      });
    });
  });
  $$("input.filter").forEach(function (input) {
    var table = document.getElementById(input.getAttribute("data-table"));
    if (!table) return;
    input.addEventListener("input", function () {
      var q = input.value.toLowerCase();
      $$("tbody tr", table).forEach(function (tr) {
        tr.style.display = !q || tr.textContent.toLowerCase().indexOf(q) >= 0 ? "" : "none";
      });
    });
  });

  // --- search ------------------------------------------------------------------------
  function why(w) {
    var bits = [];
    if (w.literal) bits.push("literal: " + (w.literal.matched || []).join(", "));
    if (w.entities) bits.push("about: " + (w.entities.via || []).slice(0, 3).join(", "));
    if (w.lexical) bits.push("words #" + w.lexical.rank);
    if (w.dense) bits.push("meaning #" + w.dense.rank + " (" + (w.dense.sim || 0).toFixed(2) + ")");
    if (w.rerank) bits.push("rerank #" + w.rerank.rank);
    if (w.delta) bits.push("offset +" + w.delta);
    return '<div class="why">' + bits.map(function (b) { return "<span>" + esc(b) + "</span>"; }).join("") + "</div>";
  }
  function resultHtml(r) {
    var title = esc(r.title) + (r.heading ? ' <small>› ' + esc(r.heading) + "</small>" : "");
    return '<div class="result"><div class="t"><a href="' + esc(r.url) + '">' + title + "</a> " + badges(r) + "</div>" +
      '<div class="p">' + esc(r.path) + (r.asserted_at ? " · written " + esc(r.asserted_at) : "") + "</div>" +
      '<div class="s">' + marks(r.snippet || r.content.slice(0, 280)) + "</div>" + why(r.why || {}) + "</div>";
  }
  function cardHtml(c) {
    if (!c) return "";
    var facts = Object.keys(c.facts || {}).map(function (k) { return esc(k) + " " + esc(c.facts[k]); }).join(" · ");
    var members = (c.members || []).map(function (m) {
      return '<li><a href="' + esc(m.url) + '">' + esc(m.name) + "</a> <small>" + esc(m.kind) + "</small>" +
        (m.state && m.state !== "live" ? " " + badge("s-" + m.state, STATE[m.state] || m.state) : "") + "</li>";
    }).join("");
    return '<div class="card"><h3><a href="' + esc(c.url) + '">' + esc(c.name) + "</a> " +
      (c.state && c.state !== "live" ? badge("s-" + c.state, STATE[c.state] || c.state) : "") + "</h3>" +
      (facts ? '<div class="facts">' + facts + "</div>" : "") + (members ? "<ul>" + members + "</ul>" : "") + "</div>";
  }
  function fallbackSearch(q) {
    return fetch("/search-index.json").then(function (r) { return r.json(); }).then(function (idx) {
      var terms = q.toLowerCase().split(/\s+/).filter(Boolean);
      var hits = idx.filter(function (d) {
        var hay = (d.t + " " + d.p + " " + d.d).toLowerCase();
        return terms.every(function (t) { return hay.indexOf(t) >= 0; });
      }).slice(0, 30);
      $("#results").innerHTML = '<p class="desc">Search service unavailable — titles only, from the static index.</p>' +
        hits.map(function (d) { return '<div class="result"><div class="t"><a href="' + esc(d.u) + '">' + esc(d.t) + "</a></div><div class=\"p\">" + esc(d.p) + "</div></div>"; }).join("");
    });
  }
  if (document.body.classList.contains("search-page")) {
    var q = new URLSearchParams(location.search).get("q") || "";
    $("#q").value = q;
    $("#ask-link").href = "/ask/?q=" + encodeURIComponent(q);
    if (q) {
      $("#results").innerHTML = '<p class="desc">Searching…</p>';
      fetch("/api/search?q=" + encodeURIComponent(q)).then(function (r) {
        if (!r.ok) throw new Error(r.status); return r.json();
      }).then(function (data) {
        $("#card").innerHTML = cardHtml(data.card);
        $("#results").innerHTML = data.results.length ? data.results.map(resultHtml).join("") : '<p class="desc">Nothing live matched.</p>';
        if (data.history && data.history.length) {
          $("#history").innerHTML = data.history.map(resultHtml).join("");
          $("#history-wrap").hidden = false;
        }
        var t = data.timings_ms || {};
        $("#search-meta").textContent = "space " + (data.space || "none") + " · " + (t.total || "?") + " ms" +
          (data.degraded && data.degraded.length ? " · degraded: " + data.degraded.join("; ") : "");
      }).catch(function () { fallbackSearch(q); });
    }
  }

  // --- ask -----------------------------------------------------------------------------
  function answerHtml(text, sources) {
    return esc(text).replace(/\[S(\d{1,2})\]/g, function (m, n) {
      var s = sources[parseInt(n, 10) - 1];
      return s ? '<a class="cite" href="' + esc(s.url) + '">[S' + n + "]</a>" : m;
    });
  }
  if (document.body.classList.contains("ask-page")) {
    var form = $("#ask-form");
    var initial = new URLSearchParams(location.search).get("q");
    var current = null;
    function ask(q) {
      $("#answer").hidden = false;
      $("#extractive").textContent = "Searching…";
      $("#generated").hidden = true; $("#gen-h").hidden = true; $("#unsupported").hidden = true;
      $("#sources").innerHTML = ""; $("#answer-card").innerHTML = "";
      fetch("/api/ask", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ q: q }) })
        .then(function (r) { return r.json().then(function (j) { return { ok: r.ok, j: j }; }); })
        .then(function (res) {
          var a = res.j;
          if (!res.ok && !a.extractive) { $("#extractive").textContent = a.detail || "Error."; return; }
          current = a;
          $("#answer-card").innerHTML = cardHtml(a.card);
          $("#extractive").innerHTML = answerHtml(a.extractive, a.sources);
          $("#sources").innerHTML = a.sources.map(function (s) {
            return '<li><a href="' + esc(s.url) + '">' + esc(s.title) + (s.heading ? " › " + esc(s.heading) : "") + "</a> " +
              '<small>' + esc(s.status) + (s.date ? " · " + esc(s.date) : "") + "</small></li>";
          }).join("");
          $("#feedback").hidden = false;
          if (a.status === "pending" && a.stream_url) stream(a);
          else if (a.note) { $("#gen-h").hidden = false; $("#gen-status").textContent = a.note; }
        }).catch(function () { $("#extractive").textContent = "The ask service is unavailable."; });
    }
    function stream(a) {
      $("#gen-h").hidden = false; $("#generated").hidden = false;
      $("#gen-status").className = "badge"; $("#gen-status").textContent = "queued";
      var es = new EventSource(a.stream_url);
      es.addEventListener("snapshot", function (ev) {
        var d = JSON.parse(ev.data);
        $("#gen-status").textContent = "writing";
        $("#generated").innerHTML = answerHtml(d.text, a.sources);
      });
      es.addEventListener("queue", function (ev) {
        var d = JSON.parse(ev.data); $("#gen-status").textContent = d.state || "queued";
      });
      es.addEventListener("final", function (ev) {
        es.close();
        var d = JSON.parse(ev.data);
        $("#gen-status").className = "badge " + d.status; $("#gen-status").textContent = d.status;
        $("#generated").innerHTML = answerHtml(d.text || "", a.sources);
        if (d.unsupported && d.unsupported.length) {
          $("#unsupported").hidden = false;
          $("#unsupported").innerHTML = "Not supported by the cited sources:<ul>" + d.unsupported.map(function (u) {
            return "<li>" + esc(u.atom ? u.atom + " — " : "") + esc(u.problem) + "</li>";
          }).join("") + "</ul>";
        }
      });
      es.onerror = function () { es.close(); $("#gen-status").textContent = "stream lost — reload for the stored answer"; };
    }
    form.addEventListener("submit", function (e) { e.preventDefault(); var q = $("#ask-q").value.trim(); if (q) ask(q); });
    $$("#feedback button").forEach(function (b) {
      b.addEventListener("click", function () {
        if (!current) return;
        fetch("/api/feedback", { method: "POST", headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ answer_id: current.answer_id, verdict: parseInt(b.getAttribute("data-v"), 10) }) });
        $("#feedback").textContent = "Thanks — recorded.";
      });
    });
    if (initial) { $("#ask-q").value = initial; ask(initial); }
  }
})();

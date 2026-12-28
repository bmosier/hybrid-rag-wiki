// The graph explorer: typed edges, document links, services. Click a node to open it.
(function () {
  "use strict";
  var el = document.getElementById("graph");
  if (!el || typeof cytoscape === "undefined") return;
  var COLORS = { doc: "#64748b", guest: "#2563eb", service: "#b45309", route: "#0d9488", database: "#7c3aed",
    config: "#9333ea", tool: "#0891b2", mount: "#a16207", iface: "#475569", fn: "#16a34a", subject: "#db2777",
    unit: "#4d7c0f", issue: "#dc2626", const: "#6b21a8", reserved: "#78716c", access: "#57534e" };
  fetch("/graph.json").then(function (r) { return r.json(); }).then(function (g) {
    var maxPr = g.nodes.reduce(function (m, n) { return Math.max(m, n.data.pr || 0); }, 0.0001);
    var cy = cytoscape({
      container: el,
      elements: g.nodes.concat(g.edges),
      wheelSensitivity: 0.25,
      style: [
        { selector: "node", style: {
          "background-color": function (n) { return COLORS[n.data("kind")] || "#94a3b8"; },
          "label": "data(label)", "font-size": 9, "color": "#6b7280", "text-valign": "bottom", "text-margin-y": 3,
          "width": function (n) { return 8 + 34 * Math.sqrt((n.data("pr") || 0) / maxPr); },
          "height": function (n) { return 8 + 34 * Math.sqrt((n.data("pr") || 0) / maxPr); },
          "opacity": function (n) { return ["retired", "never-built", "resolved"].indexOf(n.data("state")) >= 0 ? 0.45 : 1; } } },
        { selector: "edge", style: { "width": 1, "line-color": "#cbd5e1", "curve-style": "haystack", "opacity": 0.6 } },
        { selector: "edge[rel = 'links_to']", style: { "line-color": "#94a3b8" } },
        { selector: "edge[rel = 'member_of']", style: { "line-color": "#f59e0b", "width": 2 } },
        { selector: "edge[rel = 'co_mentioned']", style: { "line-style": "dashed", "opacity": 0.35 } },
        { selector: ".faded", style: { "opacity": 0.08 } },
        { selector: ".hidden", style: { "display": "none" } },
        { selector: "node:selected", style: { "border-width": 3, "border-color": "#f59e0b" } }
      ],
      layout: { name: "cose", animate: false, nodeRepulsion: 9000, idealEdgeLength: 70, numIter: 1500 }
    });
    function applyFilters() {
      var co = document.getElementById("graph-co").checked;
      var docs = document.getElementById("graph-docs").checked;
      cy.edges("[rel = 'co_mentioned']").toggleClass("hidden", !co);
      cy.nodes("[kind = 'doc']").toggleClass("hidden", !docs);
    }
    document.getElementById("graph-co").addEventListener("change", applyFilters);
    document.getElementById("graph-docs").addEventListener("change", applyFilters);
    applyFilters();
    cy.on("tap", "node", function (e) { var u = e.target.data("url"); if (u) location.href = u; });
    cy.on("mouseover", "node", function (e) {
      var hood = e.target.closedNeighborhood();
      cy.elements().addClass("faded"); hood.removeClass("faded");
      document.getElementById("graph-info").textContent = e.target.data("kind") + " · " + e.target.data("label");
    });
    cy.on("mouseout", "node", function () { cy.elements().removeClass("faded"); });
    var find = document.getElementById("graph-find");
    find.addEventListener("change", function () {
      var q = find.value.toLowerCase();
      var hit = cy.nodes().filter(function (n) { return (n.data("label") || "").toLowerCase().indexOf(q) >= 0; });
      if (hit.length) { cy.elements().unselect(); hit.select(); cy.animate({ fit: { eles: hit, padding: 80 } }, { duration: 400 }); }
    });
    var focus = location.hash.slice(1);
    if (focus && cy.getElementById(focus).length) {
      var n = cy.getElementById(focus); n.select(); cy.animate({ fit: { eles: n.closedNeighborhood(), padding: 80 } }, { duration: 400 });
    }
  });
})();

// Phase 12.5: decide straight from the queue, with buttons on each row and keyboard shortcuts.
//
// Each decision is one POST to /queue/<module>/decide (same rules as the CR page). The row
// then shows the decision and moves out of the way, so a lead can clear a queue without
// opening every CR page. The name comes from the "Your name" box of the bulk bar, which
// base.html fills from the browser's memory.
(function () {
  const form = document.getElementById("queueform");
  const rows = Array.from(document.querySelectorAll("tr.qrow"));
  if (!form || !rows.length) return;
  const status = document.getElementById("qstatus");
  const nameBox = form.querySelector('input[name="who"]');
  const DECISIONS = ["Already implemented", "Needs implementation", "Not applicable", "Monitor"];
  let current = -1;

  function say(text, bad) {
    if (!status) return;
    status.textContent = text;
    status.className = bad ? "bad" : "ok";
  }

  function focusRow(i) {
    const open = rows.filter((r) => !r.classList.contains("done"));
    if (!open.length) { current = -1; return; }
    if (i < 0) i = 0;
    if (i >= rows.length) i = rows.length - 1;
    // skip rows already decided, in the direction of travel
    const dir = i >= current ? 1 : -1;
    while (rows[i] && rows[i].classList.contains("done")) i += dir;
    if (!rows[i]) { i = rows.indexOf(open[dir > 0 ? open.length - 1 : 0]); }
    rows.forEach((r) => r.classList.remove("focus"));
    current = i;
    rows[i].classList.add("focus");
    rows[i].scrollIntoView({ block: "nearest" });
  }

  async function decide(row, decision) {
    const who = (nameBox && nameBox.value.trim()) || "";
    if (!who) {
      say("Enter your name in the box at the bottom first.", true);
      if (nameBox) { nameBox.focus(); nameBox.scrollIntoView({ block: "center" }); }
      return;
    }
    const body = new FormData();
    body.append("csrf_token", form.dataset.csrf);
    body.append("key", row.dataset.key);
    body.append("decision", decision);
    body.append("who", who);
    row.classList.add("busy");
    try {
      const r = await fetch(form.dataset.decideUrl, { method: "POST", body });
      const data = await r.json();
      if (!data.ok) { say(data.error, true); return; }
      try { localStorage.setItem("crw-name", who); } catch (e) {}
      row.classList.add("done");
      const cell = row.querySelector(".quick");
      if (cell) cell.outerHTML = '<span class="decided">✓ ' + data.decision.replace(/</g, "&lt;") + "</span>";
      say("Saved: " + data.message);
      if (rows.indexOf(row) === current) focusRow(current + 1);
    } catch (e) {
      say("Could not save (is the UI still running?)", true);
    } finally {
      row.classList.remove("busy");
    }
  }

  // buttons on each row
  rows.forEach((row, i) => {
    row.querySelectorAll("button.qd").forEach((b) =>
      b.addEventListener("click", () => { current = i; decide(row, b.dataset.decision); }));
    row.addEventListener("click", (e) => { if (!e.target.closest("a,button,input")) focusRow(i); });
  });

  // keyboard: ignored while typing in a field, and with Ctrl/Alt/Cmd held
  document.addEventListener("keydown", (e) => {
    if (e.ctrlKey || e.altKey || e.metaKey || e.target.closest("input, textarea, select")) return;
    const row = rows[current];
    if (e.key === "j" || e.key === "ArrowDown") { focusRow(current + 1); e.preventDefault(); }
    else if (e.key === "k" || e.key === "ArrowUp") { focusRow(current - 1); e.preventDefault(); }
    else if (row && /^[1-4]$/.test(e.key) && !row.classList.contains("done")) { decide(row, DECISIONS[+e.key - 1]); }
    else if (row && e.key === "x") { const c = row.querySelector('input[name="sel"]'); if (c) c.checked = !c.checked; }
    else if (row && e.key === "Enter") { location.href = row.dataset.url; }
  });
})();

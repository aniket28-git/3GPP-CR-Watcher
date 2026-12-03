// Run panel: start a job, then poll /api/job every second and show progress.
(function () {
  const $ = (id) => document.getElementById(id);
  const box = $("jobbox");
  if (!box) return;
  let timer = null;
  let watched = false;  // true once we have seen this job running in this page

  function buttons(disabled) {
    document.querySelectorAll("[data-kind], #rebuild").forEach((b) => (b.disabled = disabled));
  }

  function show(job) {
    if (!job) return;
    box.style.display = "block";
    const pct = job.total ? Math.round((100 * job.done) / job.total) : 0;
    $("bar").style.width = (job.state === "running" ? pct : 100) + "%";
    $("msg").textContent = (job.kind === "backfill" ? "Baseline · " : "Weekly run · ") + job.message;
    $("elapsed").textContent = job.elapsed + " s · " + job.done + "/" + job.total + " specs";
    const log = $("log");
    log.style.display = job.log.length ? "block" : "none";
    log.textContent = job.log.join("\n");
    log.scrollTop = log.scrollHeight;

    const res = $("result");
    if (job.state === "running") { res.className = ""; res.innerHTML = ""; buttons(true); watched = true; return; }
    buttons(false);
    clearInterval(timer); timer = null;
    // The run just ended while we watched: reload so the counters and tables update.
    // (After the reload the finished job is shown again with its result.)
    if (watched) { watched = false; $("msg").textContent += " · updating page ..."; setTimeout(() => location.reload(), 1200); }
    if (job.state === "failed") {
      res.className = "result bad"; res.textContent = job.message; return;
    }
    const r = job.result, errs = r.errors || [];
    let html = "";
    if (r.kind === "backfill") {
      html = "<strong>Baseline stored</strong> for " + r.specs_done + " specs (run #" + r.run_id + ").";
    } else {
      const c = r.counts;
      html = "<strong>" + r.events + " changes</strong>: " + c.new + " new · " + c.revised + " revised · " +
             c.status_change + " status. <a href='" + window.CRW.digestUrl + r.run_id + "'>Open digest</a>";
      if (r.baselined && r.baselined.length) html += "<br>First time seen (baselined, no changes): " + r.baselined.join(", ");
    }
    if (errs.length) html += "<br><strong>Problems:</strong><br>" + errs.map((e) => e.replace(/</g, "&lt;")).join("<br>");
    html += " · <a href=''>Refresh page</a>";
    res.className = "result " + (errs.length ? "warn" : "ok");
    res.innerHTML = html;
  }

  async function poll() {
    const r = await fetch("/api/job");
    show(await r.json());
  }

  async function start(kind) {
    $("confirm").style.display = "none";
    const body = new FormData();
    body.append("kind", kind);
    body.append("source", $("source").value);
    body.append("csrf_token", window.CRW.csrf);
    const r = await fetch("/api/run", { method: "POST", body });
    const data = await r.json();
    if (r.status === 409) { box.style.display = "block"; $("result").className = "result warn"; $("result").textContent = data.error; return; }
    $("bar").style.transition = "none"; $("bar").style.width = "0"; void $("bar").offsetWidth; $("bar").style.transition = "";
    show(data);
    if (!timer) timer = setInterval(poll, 1000);
  }

  document.querySelectorAll("[data-kind]").forEach((b) => b.addEventListener("click", () => start(b.dataset.kind)));
  const rebuild = $("rebuild"), cancel = $("cancel");
  if (rebuild) rebuild.addEventListener("click", () => ($("confirm").style.display = "block"));
  if (cancel) cancel.addEventListener("click", () => ($("confirm").style.display = "none"));

  // A run was already going when the page loaded: resume showing it.
  const job = window.CRW.job;
  if (job) { show(job); if (job.state === "running") timer = setInterval(poll, 1000); }
})();

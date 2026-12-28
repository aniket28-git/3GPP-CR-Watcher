// Phase 12.10: the watched specs as chips grouped by series, with remove and add.
// The textarea stays the real form field (and the fallback without JavaScript);
// the chips only edit its value.
(function () {
  const box = document.getElementById("specs");
  const chips = document.getElementById("specchips");
  const add = document.getElementById("specadd");
  const addBtn = document.getElementById("specaddbtn");
  const msg = document.getElementById("specmsg");
  if (!box || !chips) return;
  document.documentElement.classList.add("js");
  const SERIES = { "24": "Core network (NAS)", "36": "LTE", "38": "NR" };
  const OK = /^\d{2}\.\d{3}(-\d+)?$/;

  const read = () => box.value.split(/[\s,]+/).map((s) => s.trim()).filter(Boolean);
  const write = (list) => { box.value = list.join(", "); render(); };

  function render() {
    const list = read();
    const groups = {};
    list.forEach((s) => { const g = SERIES[s.slice(0, 2)] || "Other"; (groups[g] = groups[g] || []).push(s); });
    chips.innerHTML = "";
    ["Core network (NAS)", "NR", "LTE", "Other"].forEach((g) => {
      if (!groups[g]) return;
      const row = document.createElement("div");
      row.className = "chipgroup";
      const label = document.createElement("span");
      label.className = "chiplabel";
      label.textContent = g + " (" + groups[g].length + ")";
      row.appendChild(label);
      const wrap = document.createElement("div");
      wrap.className = "chips";
      row.appendChild(wrap);
      groups[g].sort().forEach((s) => {
        const chip = document.createElement("span");
        chip.className = "chip";
        chip.textContent = s;
        const x = document.createElement("button");
        x.type = "button";
        x.setAttribute("aria-label", "Remove " + s);
        x.textContent = "×";
        x.addEventListener("click", () => write(read().filter((v) => v !== s)));
        chip.appendChild(x);
        wrap.appendChild(chip);
      });
      chips.appendChild(row);
    });
    if (!list.length) chips.innerHTML = '<span class="hint">No specs yet: add one below.</span>';
  }

  function addSpec() {
    const v = add.value.trim();
    if (!v) return;
    if (!OK.test(v)) { msg.textContent = v + " is not a spec number (expected e.g. 38.331)."; return; }
    if (read().includes(v)) { msg.textContent = v + " is already in the list."; return; }
    msg.textContent = "";
    write(read().concat(v));
    add.value = "";
    add.focus();
  }
  addBtn.addEventListener("click", addSpec);
  add.addEventListener("keydown", (e) => { if (e.key === "Enter") { e.preventDefault(); addSpec(); } });
  box.addEventListener("input", render);
  render();
})();

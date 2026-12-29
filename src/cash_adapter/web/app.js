const $ = (id) => document.getElementById(id),
  esc = (v) =>
    String(v ?? "").replace(/[&<>"']/g, (c) => "&#" + c.charCodeAt(0) + ";"),
  usd = (v) =>
    Number(v).toLocaleString("en-US", { style: "currency", currency: "USD" }),
  pretty = (v) => esc(JSON.stringify(v, null, 2));
let token = "",
  s,
  tab = 0,
  index = 0,
  timer;
const tabs = [
  "Payments",
  "Exceptions",
  "Remittance",
  "Collections",
  "Shadow comparison",
  "Import CSV",
];
function notice(t) {
  clearTimeout(timer);
  $("message").textContent = t;
  timer = setTimeout(() => ($("message").textContent = ""), 5500);
}
window.onunhandledrejection = (e) => notice(e.reason.message);
async function api(path, body, extra = {}) {
  const raw = body instanceof File;
  const r = await fetch("/api/" + path, {
    method: body ? "POST" : "GET",
    headers: {
      Authorization: "Bearer " + token,
      ...(raw
        ? { "X-File": encodeURIComponent(body.name) }
        : { "Content-Type": "application/json" }),
      ...extra,
    },
    body: raw ? body : JSON.stringify(body),
  });
  const data = await r
    .json()
    .catch(() => ({ detail: "Unable to process request" }));
  if (!r.ok)
    throw Error(
      typeof data.detail === "string" ? data.detail : "Check your input",
    );
  return data;
}
async function refresh() {
  s = await api("state");
  $("login").hidden = true;
  $("logout").hidden = false;
  render();
}
$("login").onsubmit = (e) => {
  e.preventDefault();
  token = $("token").value;
  $("token").value = "";
  refresh();
};
$("logout").onclick = () => location.reload();
const badge = (t) => `<span class="badge ${esc(t)}">${esc(t)}</span>`;
function render() {
  const p = s.payments[index] || s.payments[0];
  $("work").innerHTML =
    `<small>RECEIVABLES &nbsp; / &nbsp; ${esc(s.actor)}</small><div class="line"><h1>Cash application</h1><button id="sample">Load sample</button><button id="post" class="primary">Post approved · mock ERP</button></div>
 <div class="stats">${Object.entries(s.totals)
   .map(
     ([k, v], i) =>
       `<article><small>${["Cash received", "Allocated, not posted", "Posted to simulator", "Unallocated"][i]}</small><b>${usd(v)}</b></article>`,
   )
   .join("")}</div>
 <nav>${tabs.map((t, i) => `<button data-tab="${i}" class="${tab === i ? "on" : ""}">${t}${i === 1 ? " · " + s.issues.length : ""}</button>`).join("")}</nav><div id="body"></div>`;
  document.querySelectorAll("[data-tab]").forEach(
    (b) =>
      (b.onclick = () => {
        tab = +b.dataset.tab;
        render();
      }),
  );
  for (const key of ["sample", "post"])
    $(key).onclick = async () => {
      if (
        key === "post" &&
        !confirm(
          "Post approved allocations to the simulator and retry open exceptions?",
        )
      )
        return;
      await api(key, {});
      await refresh();
      notice(
        key === "post"
          ? "Simulator run complete. Check posted totals."
          : "Sample reconciled",
      );
    };
  const view = $("body");
  if (tab === 0) {
    if (!p) {
      view.innerHTML =
        "<section><h2>No payments yet</h2>Load the synthetic sample or map your own CSV to begin.</section>";
      return;
    }
    view.innerHTML = `<div class="grid"><section class="queue">${s.payments.map((r, i) => `<button class="row ${r === p ? "active" : ""}" data-row="${i}"><span>${esc(r.payer_name)}<small>${esc(r.paid_at)} · ${esc(r.invoice_number || r.payment_method)}</small></span>${badge(r.status)}<strong>${usd(r.amount_usd)}</strong></button>`).join("")}</section>
 <section id="detail"><small>${esc(p.strategy?.replaceAll("_", " ") || "No match")}</small><h2>${esc(p.payer_name)}</h2><small>${esc(p.payment_id)}<br>${esc(p.source_file)}</small><p>${esc(p.notes)}</p>
 ${p.allocations.map((a) => `<div class="line">${esc(a.invoice_number)}<strong>${usd(a.amount_applied)}</strong></div>`).join("")}
 ${p.evidence.map((d) => `<details><summary>${esc(d.name)}</summary><pre>${esc(d.snippet)}</pre></details>`).join("")}
 <hr><button id="why">Explain match</button><p id="whytext"></p>
 ${p.status === "pending" ? `<small>${p.approvers.length} of ${p.required} approvals · original allocation only</small><textarea id="note" placeholder="Decision reason" aria-label="Decision reason"></textarea><button class="primary" id="approve">Approve</button> <button id="reject">Reject</button>` : badge(p.status)}
 <hr><details><summary>Alternative split · draft only</summary><p>Does not change the allocation or authorize posting.</p><textarea id="lines" placeholder="BL-1001,10.00">${esc(p.drafts[0]?.lines ?? p.allocations.map((a) => a.invoice_number + "," + a.amount_applied).join("\n"))}</textarea><textarea id="reason" placeholder="Reason for change"></textarea><button id="save">Save draft</button></details><details><summary>Review history</summary><pre>${pretty([...(p.history || []), ...p.drafts])}</pre></details></section></div>`;
    document.querySelectorAll("[data-row]").forEach(
      (b) =>
        (b.onclick = () => {
          index = +b.dataset.row;
          render();
          if (innerWidth <= 940) $("detail").scrollIntoView();
        }),
    );
    $("why").onclick = async () => {
      let box = $("whytext");
      box.textContent = "Checking evidence…";
      let d = await api("explain", { payment_id: p.payment_id });
      box.textContent =
        d.explanation + " [" + d.source + "] " + (d.draft || "");
    };
    for (const action of ["approve", "reject"])
      if ($(action))
        $(action).onclick = async () => {
          await api("decision", {
            payment_id: p.payment_id,
            version: p.version,
            action,
            note: $("note").value,
          });
          await refresh();
          notice("Decision recorded");
        };
    $("save").onclick = async () => {
      await api("draft", {
        payment_id: p.payment_id,
        lines: $("lines").value,
        note: $("reason").value,
      });
      await refresh();
      notice("Draft saved separately");
    };
    return;
  }
  if (tab === 1 || tab === 3) {
    const issues = tab === 1;
    view.innerHTML =
      "<section>" +
      ((issues ? s.issues : s.collections)
        .map(
          (a, i) =>
            `<div class="line"><b>${esc(issues ? a.payer_name : a.invoice_number)}</b>${badge(a.status)}<strong>${issues ? `${a.days} days · ${usd(a.amount_usd)}` : `${usd(a.confirmed_cents / 100)} confirmed · ${usd(a.pending_cents / 100)} pending`}</strong>${issues ? `<button data-issue="${i}">Inspect</button>` : ""}</div><p>${esc(a.reason)}</p><hr>`,
        )
        .join("") || "No records") +
      "</section>";
    document.querySelectorAll("[data-issue]").forEach(
      (b) =>
        (b.onclick = () => {
          let a = s.issues[b.dataset.issue];
          index = s.payments.findIndex(
            (r) => r.payment_id === (a.source_payment_id || a.payment_id),
          );
          tab = 0;
          render();
        }),
    );
    return;
  }
  const kind = tab === 2 ? "evidence" : tab === 4 ? "shadow" : "headers";
  view.innerHTML = `<section><h2>${tabs[tab]}</h2><p>${kind === "evidence" ? "Upload advice (PDF, EML, image or text). References link to payments for review only." : kind === "shadow" ? "Compare historical CSV: payment_id, invoice_number, amount_applied. No ledger changes." : "Map bank columns before importing USD payments. Limit: 5 MiB."}</p><input type="file" id="file"><div id="mapping"></div><pre id="result" hidden></pre>${kind === "evidence" ? s.evidence.map((d) => `<hr><b>${esc(d.name)}</b> · ${esc(d.refs.join(", "))}<pre>${esc(d.snippet)}</pre>`).join("") : ""}</section>`;
  $("file").onchange = async (e) => {
    const f = e.target.files[0];
    if (!f) return;
    const d = await api("upload/" + kind, f);
    if (kind === "evidence") {
      await refresh();
      return;
    }
    if (kind === "shadow") {
      $("result").hidden = false;
      $("result").textContent = JSON.stringify(d, null, 2);
      return;
    }
    $("mapping").innerHTML =
      d.fields
        .map(
          (field, i) =>
            `<label>${esc(field)} ${d.required.includes(field) ? "*" : ""}<select id="f${i}"><option value="">Skip</option>${d.columns.map((col) => `<option ${d.defaults[col] === field || col === field ? "selected" : ""}>${esc(col)}</option>`).join("")}</select></label>`,
        )
        .join("") +
      '<button class="primary" id="import">Import payments</button>';
    $("import").onclick = async () => {
      const mapping = Object.fromEntries(
        d.fields.map((v, i) => [$("f" + i).value, v]).filter(([k]) => k),
      );
      const report = await api("upload/payments", f, {
        "X-Mapping": encodeURIComponent(JSON.stringify(mapping)),
      });
      $("result").hidden = false;
      $("result").textContent = JSON.stringify(report, null, 2);
      s = await api("state");
      notice("Import complete. Check report below.");
    };
  };
}

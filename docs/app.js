"use strict";

function pillClass(evidence) {
  if (evidence === "VERIFIED") return "pill pill-ver";
  if (evidence === "EMULATED-MEASURED") return "pill pill-emu";
  return "pill pill-sim";
}

function fmtNum(val) {
  if (typeof val !== "number" || !Number.isFinite(val)) return String(val);
  if (Math.abs(val) >= 1000) return val.toLocaleString("en-US", { maximumFractionDigits: 1 });
  return val.toLocaleString("en-US", { minimumFractionDigits: 3, maximumFractionDigits: 3 });
}

function el(tag, className, text) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text !== undefined) node.textContent = text;
  return node;
}

function renderStageDetail(container, stage) {
  container.replaceChildren();
  const title = el("strong", "", `${stage.order}. ${stage.name}`);
  const summary = el("p", "muted", stage.summary);
  const meta = el("div", "detail-meta");

  const repoWrap = el("span", "", "Component: ");
  const link = el("a", "", stage.component);
  link.href = stage.repo_url;
  link.target = "_blank";
  link.rel = "noopener noreferrer";
  repoWrap.appendChild(link);

  meta.append(
    repoWrap,
    el("span", "", `BOM ref: ${stage.bom_ref.slice(0, 12)}`),
    el("span", "", `In: ${stage.schema_in}`),
    el("span", "", `Out: ${stage.schema_out}`),
    el("span", "", `Boundary: ${stage.boundary}`),
    el("span", pillClass(stage.evidence_class), stage.evidence_class)
  );
  container.append(title, summary, meta);
}

function renderDashboard(data) {
  const sc = data.scorecard;
  const gr = data.guardrails;

  document.getElementById("evidence-notice").textContent = data.evidence_notice;
  document.getElementById("footer-as-of").textContent = `BOM as_of: ${data.as_of} · Bundle: ${data.schema_version}`;

  const badges = document.getElementById("header-badges");
  badges.replaceChildren(
    el("span", "pill pill-ver", `Guardrails ${gr.combined_caught}/${gr.corpus_total} (${gr.combined_catch_rate_pct}%)`),
    el("span", "pill pill-sim", `Scorecard ${sc.wins}/${sc.metrics.length} wins · ${sc.journeys_passed}/${sc.journeys_total} journeys`),
    el("span", "pill pill-emu", `Live violations: ${gr.live_repo_violations}`)
  );

  const kpis = document.getElementById("kpi-grid");
  const kpiSpecs = [
    { label: "Frozen Scorecard", value: `${sc.wins} / ${sc.metrics.length} Wins`, sub: `0 losses · ${sc.journeys_passed}/${sc.journeys_total} journeys (SIMULATED)` },
    { label: "Combined CI Prevention", value: `${gr.combined_catch_rate_pct}%`, sub: `${gr.static_caught} static + ${gr.runtime_caught} runtime / ${gr.corpus_total} cases (0 FPs)` },
    { label: "Live Repo Guardrails", value: `${gr.live_repo_violations} Violations`, sub: `Across ${gr.rules_count} zero-dependency AST & workflow rules` },
    { label: "Architecture Stages", value: `${data.architecture_stages.length} Typed Stages`, sub: "Contract v1 fabric gate + Tool Guard boundary" },
  ];
  kpis.replaceChildren();
  for (const item of kpiSpecs) {
    const card = el("div", "kpi-card");
    card.append(el("div", "kpi-label", item.label), el("div", "kpi-value", item.value), el("div", "kpi-sub", item.sub));
    kpis.appendChild(card);
  }

  const flow = document.getElementById("stage-flow");
  const detail = document.getElementById("stage-detail");
  flow.replaceChildren();
  data.architecture_stages.forEach((stage, idx) => {
    const btn = el("button", idx === 0 ? "stage-btn active" : "stage-btn");
    btn.type = "button";
    btn.setAttribute("role", "listitem");
    btn.append(
      el("div", "stage-num", `STAGE ${stage.order}`),
      el("div", "stage-name", stage.name),
      el("div", "stage-comp", stage.component)
    );
    btn.addEventListener("click", () => {
      for (const b of flow.querySelectorAll(".stage-btn")) b.classList.remove("active");
      btn.classList.add("active");
      renderStageDetail(detail, stage);
    });
    flow.appendChild(btn);
  });
  if (data.architecture_stages.length > 0) {
    renderStageDetail(detail, data.architecture_stages[0]);
  }

  const tbody = document.getElementById("scorecard-metrics-body");
  tbody.replaceChildren();
  for (const row of sc.metrics) {
    const tr = document.createElement("tr");
    tr.append(
      el("td", "", row.metric),
      el("td", "num", fmtNum(row.baseline)),
      el("td", "num", fmtNum(row.candidate)),
      el("td", "verdict-win", row.verdict)
    );
    tbody.appendChild(tr);
  }

  const jStrip = document.getElementById("journeys-strip");
  jStrip.replaceChildren();
  for (const j of sc.journeys) {
    const chip = el("div", "journey-chip");
    chip.append(el("strong", "", j.scenario), el("span", "", j.candidate_pass ? "PASS" : "FAIL"));
    jStrip.appendChild(chip);
  }

  const bars = document.getElementById("hill-climb-bars");
  bars.replaceChildren();
  for (const st of gr.hill_climb_stages) {
    const wrap = el("div", "hill-row");
    const meta = el("div", "hill-meta");
    meta.append(
      el("span", "", `${st.stage}: ${st.label}`),
      el("strong", "", `${st.caught}/${st.total} (${st.catch_rate_pct}%)`)
    );
    const track = el("div", "hill-track");
    const fill = el("div", "hill-fill");
    fill.style.width = `${Math.max(0, Math.min(100, st.catch_rate_pct))}%`;
    track.appendChild(fill);
    wrap.append(meta, track);
    bars.appendChild(wrap);
  }

  const probes = document.getElementById("runtime-probes");
  probes.replaceChildren();
  for (const p of gr.runtime_probes) {
    const card = el("div", "probe-card");
    const head = el("div", "probe-head");
    head.append(el("span", "probe-id", p.probe_key), el("span", pillClass(p.evidence_class), p.evidence_class));
    card.append(head, el("div", "muted", `${p.case_id} · ${p.passed ? "PASS" : "FAIL"}`));
    probes.appendChild(card);
  }
}

fetch("data/stack_dashboard.json")
  .then((resp) => {
    if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
    return resp.json();
  })
  .then(renderDashboard)
  .catch((err) => {
    document.getElementById("evidence-notice").textContent = `Failed to load dashboard bundle: ${err.message}`;
  });

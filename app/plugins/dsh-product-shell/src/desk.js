// Generated into lib/client.js by scripts/generate-desk.mjs.
// Analysis desk views: cycles, turn timeline, artifacts, usage and rules.
// Data comes from the product shell's host proxy /api/investment/desk/*.

const deskTurnOrder = ["plan", "research", "review", "debate", "trade", "portfolio", "risk", "final"];

const deskStatusMeta = value => ({
  done: { icon: "✔", kind: "ok" },
  completed: { icon: "✔", kind: "ok" },
  blocked: { icon: "✖", kind: "danger" },
  escalated: { icon: "⚠", kind: "warn" },
  failed: { icon: "✕", kind: "danger" },
  cancelled: { icon: "■", kind: "warn" },
  cancelling: { icon: "⟳", kind: "warn" },
  interrupted: { icon: "⚠", kind: "warn" },
  queued: { icon: "○", kind: "" },
  preparing: { icon: "⟳", kind: "warn" },
  running: { icon: "⟳", kind: "warn" },
  active: { icon: "⟳", kind: "warn" },
  pending: { icon: "○", kind: "" },
}[String(value ?? "").toLowerCase()] ?? { icon: "○", kind: "" });

const deskFetch = async (path, init) => {
  const response = await fetch("/api/investment/desk" + path, {
    ...init,
    headers: { "Content-Type": "application/json", ...(init?.headers ?? {}) },
  });
  const payload = await response.json().catch(() => ({}));
  if (!response.ok || payload?.ok === false) throw new Error(payload?.error || "HTTP " + response.status);
  return payload;
};

const deskClock = seconds => {
  const value = Number(seconds);
  if (!Number.isFinite(value) || value < 0) return "—";
  const whole = Math.round(value);
  return String(Math.floor(whole / 60)).padStart(2, "0") + ":" + String(whole % 60).padStart(2, "0");
};

const deskElapsed = cycle => {
  const start = Date.parse(cycle?.started_at ?? "");
  if (!Number.isFinite(start)) return "—";
  const end = cycle?.finished_at ? Date.parse(cycle.finished_at) : Date.now();
  return deskClock((end - start) / 1000);
};

function DeskCycleList({ cycles, selected, onSelect }) {
  const h = react.createElement;
  return h("div", { className: "ia-research-rounds" },
    ...(cycles.length ? cycles.map(cycle => {
      const meta = deskStatusMeta(cycle.status);
      return h("button", {
        key: cycle.cycle_id, type: "button", className: "ia-an-report-item",
        "data-active": cycle.cycle_id === selected, "aria-pressed": cycle.cycle_id === selected,
        onClick: () => onSelect(cycle.cycle_id),
      },
        h("div", { className: "ia-an-report-title" },
          h("span", { "data-kind": meta.kind, style: { marginRight: 6 } }, meta.icon),
          (cycle.market ?? "").toUpperCase() + " · " + (cycle.symbols ?? []).join("、")),
        h("div", { className: "ia-an-report-meta" },
          (cycle.label || "") + " · " + (cycle.turn ?? "") + " " + (cycle.turn_index ?? 0) + "/" + (cycle.turns_total ?? 8)),
        h("div", { className: "ia-an-report-meta" },
          deskElapsed(cycle) + " · " + (cycle.rules_version ?? "")));
    }) : h("div", { className: "ia-empty" }, tr("ui.desk.no.cycles"))));
}

function DeskTimeline({ status }) {
  const h = react.createElement;
  const turns = status?.turns ?? {};
  return h("div", null,
    ...deskTurnOrder.map(turnId => {
      const row = turns[turnId];
      const meta = deskStatusMeta(row?.status ?? "pending");
      const gateFailures = (row?.gates ?? []).filter(item => item && item.passed === false);
      return h("div", { key: turnId, className: "ia-an-panel", style: { padding: "8px 10px", marginBottom: 6 } },
        h("div", { className: "ia-an-panel-head", style: { marginBottom: 2 } },
          h("h3", null, h("span", { "data-kind": meta.kind, style: { marginRight: 6 } }, meta.icon), turnId),
          h("span", { className: "ia-chip" }, row?.status ?? "pending"),
          row?.total ? h("span", { className: "ia-chip" }, row.done + "/" + row.total) : null),
        gateFailures.length
          ? h("div", { className: "ia-an-note", "data-kind": "err" },
              ...gateFailures.map(item => h("div", { key: item.id + item.message }, "· " + item.id + "：" + (item.message || ""))))
          : null);
    }));
}

function DeskArtifacts({ cycleId, artifacts, selectedArtifact, onSelect }) {
  const h = react.createElement;
  const active = artifacts.find(row => row.artifact_id === selectedArtifact) ?? artifacts[0];
  const [detail, setDetail] = react.useState(null);
  const [error, setError] = react.useState("");
  react.useEffect(() => {
    if (!active?.artifact_id) return undefined;
    const controller = new AbortController();
    setDetail(null);
    setError("");
    deskFetch("/artifacts?" + new URLSearchParams({ cycle_id: cycleId, artifact_id: active.artifact_id }),
      { signal: controller.signal })
      .then(payload => { if (!controller.signal.aborted) setDetail(payload.artifact); })
      .catch(failure => { if (!controller.signal.aborted) setError(String(failure?.message ?? failure)); });
    return () => controller.abort();
  }, [cycleId, active?.artifact_id]);
  if (!artifacts.length) return h("div", { className: "ia-empty" }, tr("ui.desk.empty"));
  const body = detail?.artifact_id === active.artifact_id ? detail.artifact : null;
  return h("div", { className: "ia-research-grid" },
    h("aside", { className: "ia-research-side" },
      h("div", { className: "ia-research-rounds" },
        ...artifacts.map(row => h("button", {
          key: row.artifact_id, type: "button", className: "ia-an-report-item",
          "data-active": row.artifact_id === active.artifact_id, "aria-pressed": row.artifact_id === active.artifact_id,
          onClick: () => onSelect(row.artifact_id),
        }, h("div", { className: "ia-an-report-title" }, row.name),
          h("div", { className: "ia-an-report-meta" },
            [row.symbol, row.role || row.turn, row.round ? "#" + row.round : "", row.revision ? "r" + row.revision : ""]
              .filter(Boolean).join(" · ")))))),
    h("main", { className: "ia-research-workspace" },
      h("div", { className: "ia-an-panel-head" }, h("h3", null, active?.name ?? ""),
        body ? h("span", { className: "ia-chip" }, ((body.evidence_ids ?? []).length) + tr("ui.desk.evidence.items")) : null),
      error ? h("div", { role: "alert" }, error)
        : body ? h("pre", { className: "ia-an-note", style: { whiteSpace: "pre-wrap", wordBreak: "break-word", maxHeight: 480, overflow: "auto" } },
          JSON.stringify(body, null, 2)) : h("div", { className: "ia-an-note" }, tr("ui.waiting"))));
}

function DeskUsage({ usage }) {
  const h = react.createElement;
  if (!usage) return h("div", { className: "ia-empty" }, tr("ui.desk.empty"));
  const roles = Object.entries(usage.by_role ?? {});
  return h("div", null,
    h("div", { className: "inv-ui-row" },
      h("span", { className: "ia-chip" }, tr("ui.desk.cache") + " " + (usage.cache_hit_pct ?? "—") + "%"),
      h("span", { className: "ia-chip" }, tr("ui.desk.requests") + " " + (usage.requests ?? 0)),
      h("span", { className: "ia-chip" }, tr("ui.desk.cost") + " ¥" + (usage.cost_estimate_peak ?? 0).toFixed(4))),
    h("table", { className: "ia-an-table", style: { width: "100%", marginTop: 8 } },
      h("thead", null, h("tr", null,
        h("th", null, tr("ui.desk.role")), h("th", null, "prompt"), h("th", null, "cached"),
        h("th", null, "uncached"), h("th", null, "output"))),
      h("tbody", null, ...roles.map(([role, row]) => h("tr", { key: role },
        h("td", null, role), h("td", null, row.prompt ?? 0), h("td", null, row.cached ?? 0),
        h("td", null, row.uncached ?? 0), h("td", null, row.output ?? 0))))));
}

function DeskReport({ cycleId, complete }) {
  const h = react.createElement;
  const [report, setReport] = react.useState(null);
  const [error, setError] = react.useState("");
  react.useEffect(() => {
    if (!complete) return undefined;
    const controller = new AbortController();
    setReport(null);
    setError("");
    deskFetch("/report?cycle_id=" + encodeURIComponent(cycleId), { signal: controller.signal })
      .then(payload => { if (!controller.signal.aborted) setReport(payload); })
      .catch(failure => { if (!controller.signal.aborted) setError(String(failure?.message ?? failure)); });
    return () => controller.abort();
  }, [cycleId, complete]);
  if (error) return h("div", { role: "alert" }, error);
  const final = report?.final_decision;
  if (!final || !complete) return h("div", { className: "ia-empty" }, tr("ui.desk.empty"));
  const facts = report.snapshot_facts ?? [];
  const independent = report.independent_reviews ?? [];
  const price = (value, currency, date) => value == null ? "—"
    : [value, currency, date].filter(item => item != null && item !== "").join(" ");
  return h("section", { className: "ia-an-panel" },
    h("h3", null, tr("ui.desk.report")),
    facts.length ? h("section", null, h("h4", null, tr("ui.desk.snapshot.facts")),
      h("ul", null, ...facts.map(row => {
        const { quote, latest_daily_close: daily, financial_disclosure: disclosure } = row;
        return h("li", { key: row.symbol },
          h("strong", null, row.symbol),
          h("div", null, tr("ui.desk.snapshot.quote") + " · " +
            price(quote.price, row.currency, quote.observed_at || quote.trade_date)),
          h("div", null, tr("ui.desk.snapshot.daily.close") + " · " +
            price(daily.price, row.currency, daily.trade_date)),
          h("div", null, tr("ui.desk.snapshot.disclosure") + " · " +
            (disclosure.total ? disclosure.with_date + "/" + disclosure.total : "—")));
      }))) : null,
    h("p", { style: { whiteSpace: "pre-wrap" } }, final.summary),
    h("ul", null, ...(final.decisions ?? []).map((row, index) =>
      h("li", { key: row.symbol ?? index },
        h("strong", null, [row.symbol, row.action, Number.isFinite(row.target_weight)
          ? (row.target_weight * 100).toFixed(1) + "%" : ""].filter(Boolean).join(" · ")),
        Number.isFinite(row.max_buy_price) ? h("div", null, tr("ui.desk.max.buy.price") + " · " +
          price(row.max_buy_price, facts.find(item => item.symbol === row.symbol)?.currency)) : null,
        row.reason ? h("div", null, row.reason) : null,
        row.falsify ? h("div", { className: "ia-an-note" }, row.falsify) : null))),
    ...(final.falsify_conditions ?? []).map((item, index) =>
      h("p", { className: "ia-an-note", key: index }, item)),
    independent.length ? h("section", null, h("h4", null, tr("ui.desk.independent.review")),
      ...independent.map(row => h("div", { key: row.artifact_id },
        h("strong", null, tr(row.artifact.approved ? "ui.desk.review.supported" : "ui.desk.review.objected")),
        h("p", null, row.artifact.assessment)))) : null);
}

function DeskRules({ rules, onReload, reloading }) {
  const h = react.createElement;
  if (!rules) return h("div", { className: "ia-empty" }, tr("ui.desk.empty"));
  return h("div", null,
    h("div", { className: "inv-ui-row" },
      h("span", { className: "ia-chip" }, tr("ui.desk.version") + " " + (rules.version ?? "—")),
      h("span", { className: "ia-chip" }, tr("ui.desk.turns") + " " + ((rules.desk?.turns ?? []).length)),
      h("span", { className: "ia-chip" }, tr("ui.desk.roles") + " " + Object.keys(rules.roles ?? {}).length),
      h("span", { className: "ia-chip" }, tr("ui.desk.gates") + " " + Object.keys(rules.gates ?? {}).length),
      h("button", { type: "button", className: "ia-an-btn", disabled: reloading, onClick: onReload },
        reloading ? tr("ui.desk.reloading") : tr("ui.desk.reload"))),
    h("div", { className: "ia-an-note", style: { marginTop: 8 } }, tr("ui.desk.rules.hint")),
    h("pre", { className: "ia-an-note", style: { whiteSpace: "pre-wrap", wordBreak: "break-word", maxHeight: 420, overflow: "auto" } },
      JSON.stringify(rules.policy ?? {}, null, 2)));
}

function DeskPanel({ cycleId }) {
  const h = react.createElement;
  const [cycles, setCycles] = react.useState([]);
  const [selected, setSelected] = react.useState(cycleId || "");
  const [status, setStatus] = react.useState(null);
  const [artifacts, setArtifacts] = react.useState([]);
  const [rules, setRules] = react.useState(null);
  const [tab, setTab] = react.useState("timeline");
  const [error, setError] = react.useState("");
  const [artifactId, setArtifactId] = react.useState("");
  const [changing, setChanging] = react.useState(false);
  const [market, setMarket] = react.useState("hk");
  const [symbols, setSymbols] = react.useState("");
  const [executionMode, setExecutionMode] = react.useState("task_sessions");
  const requestRef = react.useRef(null);
  const [reloading, setReloading] = react.useState(false);
  const selectedRef = react.useRef(selected);
  selectedRef.current = selected;

  react.useEffect(() => {
    let stopped = false;
    const loadCycles = async () => {
      try {
        const payload = await deskFetch("/cycles?limit=30");
        if (stopped) return;
        const rows = payload.cycles ?? [];
        setCycles(rows);
        if (!selectedRef.current && rows.length) setSelected(rows[0].cycle_id);
      } catch (failure) { if (!stopped) setError(String(failure?.message ?? failure)); }
    };
    loadCycles();
    const timer = setInterval(loadCycles, 5000);
    return () => { stopped = true; clearInterval(timer); };
  }, []);

  react.useEffect(() => {
    if (!selected) return undefined;
    let stopped = false;
    const load = async () => {
      try {
        const [statusPayload, artifactPayload, rulesPayload] = await Promise.all([
          deskFetch("/status?cycle_id=" + encodeURIComponent(selected)),
          deskFetch("/artifacts?detail=false&cycle_id=" + encodeURIComponent(selected)),
          rules ? Promise.resolve(rules) : deskFetch("/rules?section=all"),
        ]);
        if (stopped) return;
        setStatus(statusPayload);
        setArtifacts(artifactPayload.artifacts ?? []);
        if (!rules) setRules(rulesPayload);
      } catch (failure) { if (!stopped) setError(String(failure?.message ?? failure)); }
    };
    load();
    const timer = setInterval(() => { if (!stopped) load(); }, 2000);
    return () => { stopped = true; clearInterval(timer); };
  }, [selected, rules]);

  const selectCycle = id => {
    setStatus(null);
    setArtifacts([]);
    setArtifactId("");
    setError("");
    setSelected(id);
  };

  const start = async event => {
    event.preventDefault();
    const codes = symbols.trim().split(/[,，、\s]+/).filter(Boolean);
    if (!codes.length || changing) return;
    const key = market + "/" + codes.join(",") + "/" + executionMode;
    if (requestRef.current?.key !== key) {
      const suffix = globalThis.crypto?.randomUUID?.() || Date.now() + "-" + Math.random().toString(36).slice(2);
      requestRef.current = { key, id: "cyc-web-" + suffix };
    }
    setChanging(true);
    setError("");
    try {
      const result = await deskFetch("/run", { method: "POST", body: JSON.stringify({
        market, symbols: codes, cycle_id: requestRef.current.id, execution_mode: executionMode,
      }) });
      requestRef.current = null;
      selectCycle(result.cycle_id);
      setStatus(result);
      setTab("timeline");
    } catch (failure) { setError(String(failure?.message ?? failure)); }
    finally { setChanging(false); }
  };

  const changeCycle = async action => {
    setChanging(true);
    setError("");
    try {
      const next = await deskFetch("/" + action, { method: "POST", body: JSON.stringify({ cycle_id: selected }) });
      if (selectedRef.current === next.cycle_id) setStatus(next);
    } catch (failure) { setError(String(failure?.message ?? failure)); }
    finally { setChanging(false); }
  };

  const reloadRules = async () => {
    setReloading(true);
    try {
      await deskFetch("/rules/reload", { method: "POST", body: "{}" });
      setRules(await deskFetch("/rules?section=all"));
    } catch (failure) { setError(String(failure?.message ?? failure)); }
    finally { setReloading(false); }
  };

  const current = status?.cycle_id === selected ? status : null;
  const cycle = current?.cycle ?? cycles.find(row => row.cycle_id === selected) ?? null;
  const meta = deskStatusMeta(cycle?.status);
  const tabs = [["timeline", tr("ui.desk.timeline")], ["report", tr("ui.desk.report")], ["artifacts", tr("ui.desk.artifacts")],
    ["usage", tr("ui.desk.usage")], ["rules", tr("ui.desk.rules")]];

  return h("div", { className: "ia-research-grid" },
    h("aside", { className: "ia-research-side" },
      h("section", { className: "ia-an-panel ia-research-history" },
        h("div", { className: "ia-an-panel-head" }, h("h3", null, tr("ui.desk"))),
        h("form", { className: "inv-ui-row", onSubmit: start },
          h("select", { value: market, "aria-label": tr("ui.market"), onChange: event => setMarket(event.target.value) },
            ...["cn", "hk", "us", "etf"].map(code => h("option", { value: code, key: code }, code.toUpperCase()))),
          h("input", { value: symbols, "aria-label": tr("ui.desk.symbols"), placeholder: tr("ui.desk.symbols"),
            onChange: event => setSymbols(event.target.value), required: true }),
          h("select", { value: executionMode, "aria-label": tr("ui.desk.execution.mode"),
            onChange: event => setExecutionMode(event.target.value), disabled: changing },
            h("option", { value: "task_sessions" }, tr("ui.desk.mode.task.sessions")),
            h("option", { value: "lead_session" }, tr("ui.desk.mode.lead.session")),
            h("option", { value: "serial_lead" }, tr("ui.desk.mode.serial.lead"))),
          h("button", { className: "ia-an-btn", type: "submit", disabled: changing }, tr("ui.start.analysis"))),
        h(DeskCycleList, { cycles, selected, onSelect: selectCycle }))),
    h("main", { className: "ia-research-workspace" },
      h("div", { className: "ia-research-heading" },
        h("div", null,
          h("h2", null, cycle ? ((cycle.market ?? "").toUpperCase() + " · " + (cycle.symbols ?? []).join("、")) : tr("ui.desk")),
          cycle ? h("div", { className: "ia-an-note" }, selected + " · " + (cycle.rules_version ?? "")) : null)),
      error ? h("div", { className: "ia-notice", "data-kind": "err" }, error) : null,
      ...(current?.errors ?? []).map((row, index) => h("div", { className: "ia-notice", "data-kind": "err", key: index }, row.error)),
      ...(current?.data_quality ?? []).filter(row => row.severity === "block").map((row, index) =>
        h("div", { className: "ia-an-note", "data-kind": "warn", key: "gap-" + index }, row.message)),
      h("div", { className: "inv-ui-row" },
        h("span", { className: "ia-chip", "data-kind": meta.kind }, meta.icon + " " + (cycle?.status ?? "—")),
        h("span", { className: "ia-chip" }, (cycle?.turn_index ?? 0) + "/" + (cycle?.turns_total ?? 8)),
        h("span", { className: "ia-chip" }, deskElapsed(cycle)),
        h("span", { className: "ia-chip" }, (current?.evidence_count ?? 0) + tr("ui.desk.evidence.items")),
        h("span", { className: "ia-chip" }, artifacts.length + tr("ui.desk.artifacts.count")),
        !current?.historical && !cycle?.historical && ["queued", "preparing", "running"].includes(cycle?.status)
          ? h("button", { type: "button", className: "ia-an-btn", disabled: changing, onClick: () => changeCycle("cancel") }, tr("ui.stop")) : null,
        !current?.historical && !cycle?.historical && ["interrupted", "failed", "escalated"].includes(cycle?.status)
          ? h("button", { type: "button", className: "ia-an-btn", disabled: changing, onClick: () => changeCycle("resume") }, tr("ui.resume")) : null),
      h("div", { className: "ia-research-tabs ia-seg ia-tabs", role: "tablist" },
        ...tabs.map(([value, name]) => h("button", {
          key: value, type: "button", role: "tab", className: "ia-an-btn ia-research-tab",
          "aria-selected": tab === value, onClick: () => setTab(value),
        }, name))),
      tab === "timeline" ? h(DeskTimeline, { status: current })
        : tab === "report" ? h(DeskReport, { key: selected, cycleId: selected, complete: cycle?.status === "completed" })
        : tab === "artifacts" ? h(DeskArtifacts, { cycleId: selected, artifacts, selectedArtifact: artifactId, onSelect: setArtifactId })
          : tab === "usage" ? h(DeskUsage, { usage: current?.usage })
            : h(DeskRules, { rules, onReload: reloadRules, reloading })));
}

function DeskSection() {
  const h = react.createElement;
  const [rules, setRules] = react.useState(null);
  const [error, setError] = react.useState("");
  const [reloading, setReloading] = react.useState(false);
  react.useEffect(() => {
    let stopped = false;
    deskFetch("/rules?section=all")
      .then(payload => { if (!stopped) setRules(payload); })
      .catch(failure => { if (!stopped) setError(String(failure?.message ?? failure)); });
    return () => { stopped = true; };
  }, []);
  const reload = async () => {
    setReloading(true);
    try {
      await deskFetch("/rules/reload", { method: "POST", body: "{}" });
      setRules(await deskFetch("/rules?section=all"));
      setError("");
    } catch (failure) { setError(String(failure?.message ?? failure)); }
    finally { setReloading(false); }
  };
  return h("div", { className: "ia-settings-section" },
    h("h3", null, tr("ui.desk.rules")),
    h("div", { className: "ia-an-note" }, tr("ui.desk.rules.hint")),
    error ? h("div", { className: "ia-notice", "data-kind": "err" }, error) : null,
    rules ? h("div", { className: "inv-ui-row", style: { marginTop: 8 } },
      h("span", { className: "ia-chip" }, tr("ui.desk.version") + " " + (rules.version ?? "—")),
      h("span", { className: "ia-chip" }, tr("ui.desk.roles") + " " + Object.keys(rules.roles ?? {}).length),
      h("span", { className: "ia-chip" }, tr("ui.desk.gates") + " " + Object.keys(rules.gates ?? {}).length),
      h("button", { type: "button", className: "ia-an-btn", disabled: reloading, onClick: reload },
        reloading ? tr("ui.desk.reloading") : tr("ui.desk.reload"))) : null);
}

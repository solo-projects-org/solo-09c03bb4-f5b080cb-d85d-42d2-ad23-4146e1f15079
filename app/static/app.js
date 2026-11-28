// 验布热库清理前端：所有写入均走 API，日期一律 UTC 日。
const $ = (sel, root = document) => root.querySelector(sel);

async function api(path, options = {}) {
  const resp = await fetch(path, {
    headers: options.body instanceof FormData ? {} : { "Content-Type": "application/json" },
    ...options,
  });
  const data = await resp.json().catch(() => ({}));
  if (!resp.ok) {
    const err = new Error(data.error || `HTTP ${resp.status}`);
    err.details = data.details || {};
    err.status = resp.status;
    throw err;
  }
  return data;
}

function show(el, ok, text) {
  el.className = "result " + (ok ? "ok" : "err");
  el.textContent = text;
}

function fmt(n) {
  return n === null || n === undefined ? "—" : Number(n).toFixed(4);
}

function esc(v) {
  if (v === null || v === undefined || v === "") return '<span class="muted">不限</span>';
  return h(v);
}

function h(v) {
  return String(v)
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;");
}

async function refreshMeta() {
  const meta = await api("/api/meta");
  $("#utc-today").textContent = `当前 UTC 日：${meta.utc_today} ｜ 已知机台：${meta.machines.join("、") || "—"} ｜ 已知布种：${meta.fabrics.join("、") || "—"}`;
}

// ------------------------------------------------------------ 1. 导入
async function refreshImports() {
  const rows = await api("/api/imports");
  $("#import-table tbody").innerHTML = rows
    .map((r) => `<tr><td>${h(r.day)}</td><td>${r.row_count}</td><td>${h(r.imported_at)}</td></tr>`)
    .join("");
}

async function refreshQueue() {
  const el = $("#import-queue");
  if (!el) return;
  const q = await api("/api/imports/queue");
  const active = q.active_days.map((d) => `<span class="tag tag-machine">处理中 ${h(d)}</span>`);
  const waiting = Object.entries(q.waiting_counts)
    .map(([d, n]) => `<span class="tag tag-fabric">排队 ${h(d)} ×${n}</span>`);
  if (!active.length && !waiting.length) {
    el.className = "queue";
    el.innerHTML = `调度：最多 ${q.max_parallel_days} 个 UTC 日并行处理，同日文件逐份排队（当前空闲）`;
  } else {
    el.className = "queue queue-busy";
    el.innerHTML = `调度：最多 ${q.max_parallel_days} 个 UTC 日并行　` +
      [...active, ...waiting].join(" ");
  }
}

let importInFlight = 0;
setInterval(() => {
  if (!document.hidden) refreshQueue().catch(() => {});
}, 1500);

$("#import-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  const fd = new FormData(e.target);
  const submittedDay = fd.get("day");
  importInFlight += 1;
  show($("#import-result"), true,
    `已提交 ${submittedDay} 的导入，等待调度（同日逐份处理、跨日最多两日并行）……`);
  refreshQueue().catch(() => {});
  try {
    const r = await api("/api/imports", { method: "POST", body: fd });
    show($("#import-result"), true, `导入成功：${r.day}，${r.imported_rows} 行`);
    e.target.reset();
    await Promise.all([refreshImports(), refreshMeta()]);
  } catch (err) {
    show($("#import-result"), false, `导入失败：${err.message}` + detailText(err.details));
  } finally {
    importInFlight -= 1;
    refreshQueue().catch(() => {});
  }
});

// ------------------------------------------------------------ 2. 报表
async function refreshReports() {
  const rows = await api("/api/reports");
  $("#report-table tbody").innerHTML = rows
    .map(
      (r) => `<tr>
        <td>${r.id}</td><td>${h(r.name)}</td><td>${h(r.start_day)}</td><td>${h(r.end_day)}</td>
        <td>${esc(r.machine)}</td><td>${esc(r.fabric)}</td>
        <td><button class="small" data-id="${r.id}">查报表</button></td>
      </tr>`
    )
    .join("");
  $("#report-table tbody").querySelectorAll("button").forEach((btn) =>
    btn.addEventListener("click", () => queryReport(btn.dataset.id))
  );
}

function detailText(details) {
  if (!details || Object.keys(details).length === 0) return "";
  return "\n" + JSON.stringify(details, null, 2);
}

$("#report-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  const f = new FormData(e.target);
  const body = {
    name: f.get("name"),
    start_day: f.get("start_day"),
    end_day: f.get("end_day"),
    machine: f.get("machine") || null,
    fabric: f.get("fabric") || null,
  };
  try {
    const r = await api("/api/reports", { method: "POST", body: JSON.stringify(body) });
    show($("#report-result"), true, `登记成功：#${r.id} ${r.name}（覆盖 ${r.days_covered} 个 UTC 日）`);
    e.target.reset();
    await refreshReports();
  } catch (err) {
    let extra = "";
    if (err.details.blocked_sealed_days) {
      extra = "\n冲突封存日：\n" + err.details.blocked_sealed_days
        .map((b) => `· ${b.day}（仅保留按${b.sealed_dimension === "machine" ? "机台" : "布种"}汇总）：${b.reason}`)
        .join("\n");
    } else {
      extra = detailText(err.details);
    }
    show($("#report-result"), false, `登记被拒绝：${err.message}${extra}`);
  }
});

async function queryReport(id) {
  try {
    const r = await api(`/api/reports/${id}`);
    show($("#report-result"), true, renderSeries(`报表 #${r.report_id} ${r.report_name}`, r));
  } catch (err) {
    show($("#report-result"), false, `查询失败：${err.message}` + detailText(err.details));
  }
}

// ------------------------------------------------------------ 3. 封存
async function refreshSeals() {
  const rows = await api("/api/seals");
  $("#seal-table tbody").innerHTML = rows
    .map((s) => {
      const dim = s.dimension === "machine" ? "按机台" : "按布种";
      const groups = s.groups
        .map((g) => `${h(g.key_name)}: 米=${g.meters}, 疵点=${g.defects}`)
        .join("；");
      return `<tr><td>${s.day}</td>
        <td><span class="tag tag-${s.dimension}">${dim}</span></td>
        <td>${h(s.sealed_at)}</td><td>${h(groups)}</td></tr>`;
    })
    .join("");
}

$("#seal-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  const f = new FormData(e.target);
  const body = { day: f.get("day"), dimension: f.get("dimension") };
  try {
    const r = await api("/api/seals", { method: "POST", body: JSON.stringify(body) });
    const lines = r.summary_groups.map(
      (g) => {
        const key = g[r.dimension];
        return `· ${key}: 米数=${g.meters}, 疵点=${g.defects}, 密度=${fmt(g.density)}`;
      }
    );
    show(
      $("#seal-result"),
      true,
      `封存成功：${r.day} 按${r.dimension === "machine" ? "机台" : "布种"}汇总，` +
        `删除明细 ${r.detail_rows_deleted} 行\n` + lines.join("\n")
    );
    e.target.reset();
    await Promise.all([refreshSeals(), refreshImports(), refreshMeta()]);
  } catch (err) {
    const d = err.details || {};
    let text = `封存未执行，明细保留：${err.message}`;
    if (d.unserveable_reports) {
      text += `\n所选【${d.requested_dimension === "machine" ? "按机台" : "按布种"}】无法供数的报表：\n` +
        d.unserveable_reports.map((b) => `· #${b.report_id} ${b.report_name}（机台=${b.machine ?? "不限"} 布种=${b.fabric ?? "不限"}）：${b.reason}`).join("\n");
      text += `\n备选【${d.alternative_dimension === "machine" ? "按机台" : "按布种"}】无法供数的报表：\n` +
        (d.alternative_unserveable_reports.length
          ? d.alternative_unserveable_reports.map((b) => `· #${b.report_id} ${b.report_name}：${b.reason}`).join("\n")
          : "（无，备选分组可以整日封存）");
    } else {
      text += detailText(d);
    }
    show($("#seal-result"), false, text);
  }
});

// ------------------------------------------------------------ 4. 临时查询
function renderSeries(title, r) {
  const head = `${title}\n区间 ${r.start_day} ~ ${r.end_day}，机台=${r.machine ?? "不限"}，布种=${r.fabric ?? "不限"}`;
  const totals = `\n合计：米数=${r.total_meters}，疵点=${r.total_defects}，密度=${fmt(r.density)}`;
  const table =
    "\n按日：\n" +
    r.per_day
      .map((d) => {
        const src = d.source === "detail" ? "明细" : d.source ? `汇总(${d.source.split(":")[1]})` : "无数据";
        return `  ${d.day}  米=${d.meters}  疵点=${d.defects}  密度=${fmt(d.density)}  [${src}]`;
      })
      .join("\n");
  const warn = r.unsourceable_sealed_days && r.unsourceable_sealed_days.length
    ? "\n警告：以下封存日无法按所选维度取数，未计入合计：\n" +
      r.unsourceable_sealed_days.map((w) => `  · ${w.day}：${w.reason}`).join("\n")
    : "";
  return head + totals + table + warn;
}

$("#query-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  const f = new FormData(e.target);
  const body = {
    start_day: f.get("start_day"),
    end_day: f.get("end_day"),
    machine: f.get("machine") || null,
    fabric: f.get("fabric") || null,
  };
  try {
    const r = await api("/api/query", { method: "POST", body: JSON.stringify(body) });
    show($("#query-result"), true, renderSeries("临时查询结果", r));
  } catch (err) {
    show($("#query-result"), false, `查询失败：${err.message}` + detailText(err.details));
  }
});

// ------------------------------------------------------------ 初始化
(async function init() {
  await Promise.all([refreshMeta(), refreshImports(), refreshReports(), refreshSeals(), refreshQueue()]).catch((e) =>
    console.error(e)
  );
})();

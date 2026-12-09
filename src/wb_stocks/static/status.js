const byId = (id) => document.getElementById(id);
const text = (id, value) => { if (byId(id)) byId(id).textContent = value ?? "—"; };
const msk = (value) => value ? new Date(value).toLocaleString("ru-RU", { timeZone: "Europe/Moscow" }) : "ещё выполняется";
const cell = (value, className = "") => {
  const td = document.createElement("td");
  td.textContent = value ?? "—";
  td.className = className;
  return td;
};

async function refresh() {
  const response = await fetch("/api/status", { cache: "no-store" });
  if (!response.ok) return;
  const data = await response.json();
  text("active", data.service.active_run ? "да" : "нет");
  text("token", data.service.token_configured ? "настроен" : "не настроен");
  text("skipped", data.service.scheduler.skipped_runs);
  byId("run-button").disabled = data.service.active_run;
  const run = data.last_run;
  if (!run) return;
  text("run-status", run.status);
  text("run-source", run.source);
  text("run-started", msk(run.started_at));
  text("run-finished", run.finished_at ? msk(run.finished_at) : "ещё выполняется");
  text("run-duration", run.duration_seconds);
  text("run-lag", run.lag_seconds);
  text("run-warehouse", run.warehouse_id);
  text("run-error", run.error || "");
  for (const key of ["total", "updated", "failed", "pending"]) text(key, run[key]);
  const rows = data.items.map((item) => {
    const row = document.createElement("tr");
    row.append(
      cell(item.barcode), cell(item.chrt_id), cell(item.desired_amount),
      cell(item.status, item.status), cell(item.attempts),
      cell(item.last_status_code), cell(item.last_error || "", "error-text"),
    );
    return row;
  });
  byId("items").replaceChildren(...rows);
}

byId("run-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  byId("run-button").disabled = true;
  const response = await fetch("/api/runs", { method: "POST" });
  text("notice", response.status === 202 ? "Проход запущен" : "Проход уже выполняется");
  await refresh();
});

refresh().catch((error) => text("notice", `Ошибка обновления статуса: ${error}`));
setInterval(() => refresh().catch(() => {}), 5000);

(() => {
  const board = document.querySelector("[data-schedule]");
  const dialog = document.getElementById("schedule-dialog");
  let offset = Date.parse(document.body.dataset.now) - Date.now();
  const pad = n => String(n).padStart(2, "0");
  const clocks = document.querySelectorAll(".countdown");
  function tick() {
    for (const clock of clocks) {
      const seconds = Math.ceil((Date.parse(clock.dateTime) - Date.now() - offset) / 1000);
      const days = Math.floor(seconds / 86400);
      const time = [Math.floor(seconds / 3600) % 24, Math.floor(seconds / 60) % 60, seconds % 60];
      clock.textContent = seconds <= 0 ? "◷ 正在恢复" :
        "◷ " + (days ? days + "天 " : "") + time.map(pad).join(":");
    }
  }
  if (clocks.length) {
    tick();
    setInterval(tick, 1000);
  }
  for (const el of document.querySelectorAll("time[title]")) {
    el.addEventListener("click", event => {
      event.preventDefault();
      window.alert(el.title);
    });
    el.addEventListener("keydown", event => {
      if (event.key === "Enter") el.click();
    });
  }

  let checking = false;
  async function synchronize() {
    if (document.hidden || checking) return;
    checking = true;
    try {
      const result = await fetch(document.body.dataset.versionUrl, {cache:"no-store"});
      if (!result.ok || result.redirected) return;
      const state = await result.json();
      offset = Date.parse(state.now) - Date.now();
      const expired = [...clocks].some(el => Date.parse(el.dateTime) <= Date.parse(state.now));
      if (board ? String(state.version) === board.dataset.version && board.dataset.today === state.day : !expired) return;
      if (!board && document.querySelector("form:focus-within, textarea, input:checked")) return;
      if (dialog?.open || document.querySelector("[data-row]:checked,form:focus-within,details[open] input:focus")) {
        const hint = dialog?.open ? document.getElementById("schedule-status") : document.getElementById("schedule-hint");
        if (hint) {
          hint.hidden = false;
          hint.textContent = "排期已有更新，提交时将复核相关位置。";
        }
      } else if (board || document.querySelector(".countdown")) {
        location.reload();
      }
    } catch { /* Recheck on the next tick. */ }
    finally { checking = false; }
  }
  if (board || clocks.length) {
    setInterval(synchronize, 15000);
    document.addEventListener("visibilitychange", synchronize);
  }
  if (!board) return;

  const form = dialog.querySelector("form");
  const status = document.getElementById("schedule-status");
  const report = document.getElementById("schedule-report");
  const preview = document.getElementById("schedule-preview");
  const confirm = document.getElementById("schedule-confirm");
  const refresh = document.getElementById("schedule-refresh");
  const labels = {
    move:"移动稿件", swap:"替换稿件", assign:"添加稿件", extra:"增设临时栏目", delete:"删除临时发布位",
    skip:"本期停发", open:"恢复本期", fill:"自动补位", pull:"撤下稿件", unlock:"解除手动排期",
    week:"按时间重排", restore:"恢复稿件", permanent:"转为撤稿", extend:"延长冷却", reset:"重设冷却",
    cool:"转为临时撤稿", settings:"撤稿设置", undo:"撤销排期操作"
  };
  let params, ticket, savedData, tab, loading = false, revision = 0;
  function invalidate() {
    revision++;
    ticket = null;
    status.textContent = "";
    report.replaceChildren();
    confirm.hidden = true;
    preview.hidden = false;
    preview.textContent = "预览影响";
    refresh.hidden = true;
  }

  function filterPicks() {
    const query = document.getElementById("pick-query").value.trim().toLowerCase();
    let n = 0;
    for (const el of form.querySelectorAll("[data-pick]")) {
      const radio = el.querySelector("input");
      el.hidden = el.dataset.pick !== tab || el.dataset.column !== params.column ||
        radio.value === params.work || !(el.textContent + el.dataset.pen).toLowerCase().includes(query);
      radio.disabled = el.hidden;
      if (el.hidden) radio.checked = false;
      else n++;
    }
    document.getElementById("pick-empty").hidden = n > 0;
    for (const b of form.querySelectorAll("[data-tab]")) b.classList.toggle("primary", b.dataset.tab === tab);
  }

  function add(parent, tag, value) {
    const node = document.createElement(tag);
    node.textContent = value;
    parent.append(node);
    return node;
  }

  function render(result) {
    status.textContent = result.note || "";
    if (result.changes.length) {
      add(report, "strong", "涉及 " + result.changes.length + " 篇稿件");
      const list = add(report, "ol", "");
      list.className = "move-list";
      for (const change of result.changes) {
        const row = add(list, "li", change.title);
        add(row, "small", [change.channel, change.author, change.editor, change.before + " → " + change.after].join(" · "));
      }
    }
    if (result.places.length) add(report, "p", result.places.join("、"));
    for (const row of result.stock) {
      add(report, "strong", row.channel + " · 库存及未来 28 天");
      const metrics = add(report, "dl", "");
      metrics.className = "impact";
      const fields = {usable:"可用存稿", first:"最早自然缺稿",missing:"自然缺稿",held:"人工空缺",stopped:"停发",
                      temporary:"临时用稿",empty_temp:"临时空位"};
      for (const [key, title] of Object.entries(fields)) {
        const a = row.before[key] ?? "暂无", b = row.after[key] ?? "暂无";
        if (a === b && !["usable","first","missing"].includes(key)) continue;
        add(metrics, "dt", title);
        add(metrics, "dd", a === b ? a : a + " → " + b);
      }
      const coverage = value => value.regular ? value.filled + "/" + value.regular : "按需";
      add(metrics, "dt", "常规有稿");
      add(metrics, "dd", coverage(row.before) + " → " + coverage(row.after));
    }
  }

  async function submit(commit) {
    if (loading || (commit && !ticket)) return;
    if (!commit) {
      invalidate();
      if (!form.reportValidity()) return;
      savedData = new URLSearchParams({...params, ...Object.fromEntries(new FormData(form))});
      if (savedData.has("minutes")) {
        const n = Number(savedData.get("minutes")) * Number(document.getElementById("cooldown-unit").value);
        if (!Number.isSafeInteger(n) || n < 1 || n > 5256000) {
          status.textContent = "请输入有效时长，上限为 3650 天。";
          return;
        }
        savedData.set("minutes", String(n));
      }
      if (params.op === "move") savedData.set("targetRevision", form.elements.target.selectedOptions[0]?.dataset.revision || "");
      const chosen = form.querySelector("[name=chosen]:checked");
      if (chosen && !chosen.disabled && chosen.dataset.revision) savedData.set("chosenRevision", chosen.dataset.revision);
      if (["assign","swap"].includes(params.op) && !savedData.has("chosen")) {
        status.textContent = "请先选择稿件。";
        return;
      }
    }
    const mark = revision;
    const body = new URLSearchParams(savedData);
    if (commit) body.set("ticket", ticket);
    const buttons = dialog.querySelectorAll("button");
    buttons.forEach(b => b.disabled = true);
    loading = true;
    status.textContent = commit ? "正在保存…" : "正在核对排期…";
    try {
      const response = await fetch(board.dataset.action, {method:"POST",body,
        headers:{"X-CSRFToken":board.querySelector("[name=csrfmiddlewaretoken]").value}});
      if (response.redirected) { location.assign(response.url); return; }
      if (response.status === 403) throw new Error("当前账户没有这项权限。");
      const result = await response.json();
      if (commit && response.ok) { location.reload(); return; }
      if (!dialog.open || mark !== revision) return;
      if (!response.ok) {
        invalidate();
        refresh.hidden = false;
        preview.textContent = "按最新排期重新预览";
        status.textContent = result.error;
        if (response.status === 409) {
          for (const name of ["workRevision", "slotRevision"]) delete params[name];
          form.querySelectorAll("[data-revision]").forEach(el => delete el.dataset.revision);
        }
        return;
      }
      render(result);
      ticket = result.ticket;
      confirm.hidden = !ticket;
      preview.hidden = Boolean(ticket);
      confirm.textContent = params.op === "delete" ? "确认删除" : "确认调整";
      if (ticket) confirm.scrollIntoView({block:"nearest"});
    } catch (error) {
      status.textContent = error.message + " 请检查连接后重试。";
    } finally {
      loading = false;
      buttons.forEach(b => b.disabled = false);
    }
  }

  function openAction(source, target) {
    form.reset();
    invalidate();
    params = {...source.dataset};
    delete params.bulk;
    const op = params.op;
    const context = source.closest(".calendar-card,tr");
    if (context && params.slot) params.slotRevision = context.dataset.slotVersion;
    if (context && params.work) params.workRevision = context.dataset.workVersion;
    const notes = [];
    if (context) notes.push((context.querySelector(".calendar-title,td a") || context.querySelector(".tag"))?.textContent);
    if (source.hasAttribute("data-bulk")) {
      params.ids = [...board.querySelectorAll("[data-row]:checked")].map(x => x.value).join(",");
      if (!params.ids) { window.alert("请先勾选稿件。"); return; }
    }
    if (params.ids) notes.push("已选 " + params.ids.split(",").length + " 篇");
    if (params.day) notes.push(params.day);
    if (op === "delete") notes.push("请在预览中核对日期和稿件，再确认删除。");
    if (op === "extend") notes.push("从原恢复时间累加");
    if (op === "reset") notes.push("从本次操作重新计时，指定时间优先");
    if (op === "pull") notes.push("原常规位将保留空缺，其他稿件日期不变。");
    if (op === "week") notes.push("仅重排该周尚未过期的常规稿件，同时解除这些稿件的手动固定。");
    if (op === "undo") notes.push(source.title);
    document.getElementById("schedule-title").textContent = labels[op];
    document.getElementById("schedule-context").textContent = notes.filter(Boolean).join(" · ");
    for (const group of form.querySelectorAll("[data-show]")) {
      group.hidden = !group.dataset.show.split(" ").includes(op);
      for (const element of group.querySelectorAll("input,select")) element.disabled = group.hidden;
    }
    dialog.showModal();
    if (op === "move") {
      const select = form.elements.target;
      for (const option of select.options) {
        option.disabled = option.hidden = option.dataset.column !== params.column || option.dataset.existing === params.work;
      }
      select.value = target || [...select.options].find(o => !o.disabled)?.value || "";
      if (!select.value) {
        status.textContent = "至下周日暂无可移动的同栏目常规位。";
        preview.hidden = true;
        return;
      }
    }
    if (["assign","swap"].includes(op)) {
      tab = "available";
      filterPicks();
    } else if (!["pull","extra","extend","reset","settings","cool"].includes(op)) {
      submit(false);
    }
  }

  board.addEventListener("click", event => {
    const b = event.target.closest("button[data-op]");
    if (b) openAction(b);
  });
  board.querySelector("[data-check-all]")?.addEventListener("change", e => {
    board.querySelectorAll("[data-row]").forEach(el => el.checked = e.target.checked);
  });
  form.addEventListener("submit", e => { e.preventDefault(); submit(false); });
  form.addEventListener("input", e => {
    invalidate();
    if (e.target.id === "pick-query") filterPicks();
  });
  form.addEventListener("click", e => {
    if (e.target.dataset.tab) {
      tab = e.target.dataset.tab;
      invalidate();
      filterPicks();
    }
    if (e.target.dataset.minutes) {
      document.getElementById("cooldown-unit").value = "1";
      form.elements.minutes.value = e.target.dataset.minutes;
      form.elements.until.value = "";
      invalidate();
    }
  });
  preview.onclick = () => submit(false);
  confirm.onclick = () => submit(true);
  refresh.onclick = () => location.reload();
  dialog.querySelectorAll("[data-close]").forEach(b => b.onclick = () => dialog.close());
  dialog.addEventListener("cancel", e => { if (loading) e.preventDefault(); });
  const switcher = board.querySelector("[data-week]");
  if (switcher) switcher.onclick = () => {
    switcher.textContent = board.classList.toggle("wide-week") ? "按天查看" : "切换周视图";
  };

  let drag;
  const targets = [...board.querySelectorAll("[data-target]")];
  board.addEventListener("dragstart", event => {
    drag = event.target.closest("[draggable=true]")?.querySelector("[data-op=move]");
    if (!drag) return;
    event.dataTransfer.setData("text/plain", drag.dataset.work);
    for (const t of targets) {
      if (t.dataset.column === drag.dataset.column && t.dataset.work !== drag.dataset.work) t.classList.add("drop-valid");
    }
  });
  board.addEventListener("dragover", event => {
    const t = event.target.closest(".drop-valid");
    if (drag && t) { event.preventDefault(); t.classList.add("drop-over"); }
  });
  board.addEventListener("dragleave", event => event.target.closest(".drop-valid")?.classList.remove("drop-over"));
  board.addEventListener("drop", event => {
    const t = event.target.closest(".drop-valid");
    if (drag && t) { event.preventDefault(); openAction(drag,t.dataset.target); }
  });
  board.addEventListener("dragend", () => {
    drag = null;
    for (const t of targets) t.classList.remove("drop-valid", "drop-over");
  });
})();

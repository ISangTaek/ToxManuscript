const taskToggle = document.querySelector("#select-tasks");
if (taskToggle) {
  const tasks = [...document.querySelectorAll('input[name="tasks"]')];
  taskToggle.disabled = !tasks.length;
  taskToggle.addEventListener("change", () => {
    for (const task of tasks) task.checked = taskToggle.checked;
  });
  for (const task of tasks) {
    task.addEventListener("change", () => {
      taskToggle.checked = tasks.every(input => input.checked);
      taskToggle.indeterminate = !taskToggle.checked && tasks.some(input => input.checked);
    });
  }
}

const mailCollection = document.querySelector("[data-mail-collection]");
if (mailCollection) {
  const message = mailCollection.querySelector("[data-collection-message]");
  const done = mailCollection.querySelector("button");
  mailCollection.showModal();
  mailCollection.addEventListener("close", () => window.location.reload());
  async function checkMailCollection() {
    try {
      const response = await fetch(mailCollection.dataset.mailCollection, { cache: "no-store" });
      if (response.redirected) {
        window.location.reload();
        return;
      }
      if (response.ok) {
        const status = await response.json();
        if (!status.busy) {
          message.textContent = status.error ? "收件中断，请查看邮箱状态。" :
            (status.passed ? `收件完成，自动盘点通过 ${status.passed} 篇。` : "收件完成。");
          done.disabled = false;
          return;
        }
        message.textContent = status.phase === "inventory" ? "自动盘点中……" : "正在增量收件……";
      }
    } catch {
      // The request is stored on the server, so retry after a network interruption.
    }
    window.setTimeout(checkMailCollection, 2000);
  }
  window.setTimeout(checkMailCollection, 2000);
}

for (const revision of document.querySelectorAll('select[name="revision"]')) {
  revision.addEventListener("change", () => {
    const option = revision.selectedOptions[0];
    if (!option?.dataset.author) return;
    revision.form.elements.author.value = option.dataset.author;
    revision.form.elements.channel.value = option.dataset.channel;
  });
}

const calendar = document.querySelector("[data-calendar]");
if (calendar) {
  const dialog = calendar.querySelector("dialog");
  const select = document.querySelector("#move-select");
  const selectLabel = document.querySelector("#move-select-label");
  const status = document.querySelector("#move-status");
  const list = document.querySelector("#move-changes");
  const confirm = document.querySelector("#move-confirm");
  const targets = [...calendar.querySelectorAll("[data-target]")];
  let drag = null;
  let move = null;
  let requestId = 0;

  function clearHighlights() {
    for (const item of targets) item.classList.remove("drop-valid", "drop-over");
  }

  async function submit(commit) {
    const id = ++requestId;
    confirm.disabled = true;
    select.disabled = commit;
    status.textContent = commit ? "正在保存…" : "正在检查受影响的稿件…";
    if (!commit) list.replaceChildren();
    try {
      const body = new URLSearchParams({
        work: move.work, target: move.target, version: calendar.dataset.version,
        commit: commit ? "1" : "0", csrfmiddlewaretoken: calendar.querySelector('[name="csrfmiddlewaretoken"]').value
      });
      const response = await fetch(calendar.dataset.url, { method: "POST", body });
      const result = await response.json();
      if (id !== requestId || !dialog.open) return;
      if (!response.ok) throw new Error(result.error || "日历调整失败，请刷新页面后重试。");
      if (commit) {
        window.location.reload();
        return;
      }
      status.textContent = result.changes.length ? "确认后将保存以下日期调整。" : "当前安排无需调整。";
      for (const change of result.changes) {
        const row = document.createElement("li");
        const title = document.createElement("strong");
        title.textContent = change.title;
        const dates = document.createElement("small");
        dates.textContent = (change.before || "未排期") + " → " + (change.after || "未排期") + " · " + change.editor;
        row.append(title, dates);
        list.append(row);
      }
      confirm.disabled = !result.changes.length;
    } catch (error) {
      if (id === requestId) status.textContent = error.message;
    } finally {
      if (id === requestId) select.disabled = false;
    }
  }

  function open(work, channel, target) {
    const available = targets.filter(item => item.dataset.channel === channel && item.dataset.work !== work);
    select.replaceChildren(...available.map(item => new Option(item.dataset.label, item.dataset.target)));
    selectLabel.hidden = Boolean(target);
    if (target) select.value = target;
    move = { work, target: target || select.value };
    list.replaceChildren();
    dialog.showModal();
    if (move.target) submit(false);
    else {
      status.textContent = "本周没有可调整的同栏目发布位。";
      confirm.disabled = true;
    }
  }

  calendar.addEventListener("dragstart", event => {
    const card = event.target.closest("[data-work]");
    if (!card || event.target !== card) return;
    drag = { work: card.dataset.work, channel: card.dataset.sourceChannel };
    event.dataTransfer.setData("text/plain", drag.work);
    event.dataTransfer.effectAllowed = "move";
    for (const item of targets) {
      if (item.dataset.channel === drag.channel && item.dataset.work !== drag.work) item.classList.add("drop-valid");
    }
  });
  calendar.addEventListener("dragover", event => {
    const target = event.target.closest(".drop-valid");
    if (!drag || !target) return;
    event.preventDefault();
    event.dataTransfer.dropEffect = "move";
    target.classList.add("drop-over");
  });
  calendar.addEventListener("dragleave", event => {
    const target = event.target.closest(".drop-valid");
    if (target && !target.contains(event.relatedTarget)) target.classList.remove("drop-over");
  });
  calendar.addEventListener("drop", event => {
    const target = event.target.closest(".drop-valid");
    if (!drag || !target) return;
    event.preventDefault();
    const { work, channel } = drag;
    drag = null;
    clearHighlights();
    open(work, channel, target.dataset.target);
  });
  calendar.addEventListener("dragend", () => { drag = null; clearHighlights(); });
  calendar.querySelectorAll("[data-move]").forEach(button => button.addEventListener("click", () => {
    open(button.dataset.move, button.dataset.channelId);
  }));
  select.addEventListener("change", () => { move.target = select.value; submit(false); });
  confirm.addEventListener("click", () => submit(true));
  document.querySelector("#move-cancel").addEventListener("click", () => dialog.close());
  dialog.addEventListener("close", () => { requestId += 1; });
}

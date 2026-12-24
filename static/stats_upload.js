(() => {
  const form = document.getElementById("stat-upload");
  const el = id => document.getElementById(id);
  const check = el("batch-check");
  if (check) {
    const accept = check.elements.accept;
    if (!accept) return;
    function validate() {
      const selected = Array.from(check.querySelectorAll("input[name=ticket]:checked"));
      const repeats = key => new Set(selected.map(input => input.dataset[key])).size < selected.length;
      accept.setCustomValidity(!selected.length ? "请选择至少一份文件" : repeats("day") ? "同一天只可选择一份文件" : repeats("digest") ? "请勿重复选择相同内容" : "");
    }
    check.addEventListener("change",validate);
    validate();
  }
  if (!form) return;
  const today = form.dataset.today;
  const day = el("id_stat_day"), past = el("past"), list = el("files-list");
  let locked = Boolean(form.dataset.picked), generation = 0;
  function render() {
    const many = el("id_file").files.length > 1;
    form.querySelector(".date-switch").hidden = many;
    el("one-day").hidden = many;
    day.disabled = many || !past.checked;
    el("day-picker").hidden = day.disabled;
    if (past.checked && day.value >= today) day.value = day.max;
    el("hint").textContent = "统计日期 · " + (past.checked ? day.value : today) + "（北京时间）";
  }
  for (const input of [past, el("today"), day]) input.addEventListener("change", () => {locked = true;render();});
  render();
  el("id_file").addEventListener("change", async event => {
    const files = Array.from(event.target.files), turn = ++generation;
    render();
    list.replaceChildren();
    const submit = el("preview-button");
    submit.disabled = true;
    if (!files.length || files.length > 31 || files.some(f => f.size>5242880) || files.reduce((n,f)=>n+f.size,0)>62914560) {
      list.textContent = "请核对文件数量及大小。";
      return;
    }
    const data = new FormData();
    data.append("csrfmiddlewaretoken", form.elements.csrfmiddlewaretoken.value);
    data.append("inspect","1");
    files.forEach(f => data.append("names", f.name));
    try {
      const response = await fetch(form.action, {method:"POST",body:data});
      const result = await response.json();
      if(turn !== generation) return;
      result.files.forEach(([guess, source], i) => {
        const row = document.createElement("div");
        row.className = "file-check";
        const title = document.createElement("strong");
        title.textContent = files[i].name;
        row.append(title);
        const info = document.createElement("small");
        info.textContent = source + (guess ? " · " + guess : "，请手动核对日期");
        if (!guess) info.className = "accent";
        row.append(info);
        if (files.length === 1) {
          if (guess && !locked) {
            el(guess === today ? "today" : "past").checked = true;
            day.value = guess;
          }
        } else {
          const input = document.createElement("input");
          input.type = "date"; input.name = "date_"+i;
          input.setAttribute("aria-label",files[i].name+" 统计日期");
          input.min = "2012-01-01"; input.max = today; input.value = guess || "";
          row.append(input);
        }
        list.append(row);
      });
      render();
      submit.disabled = false;
    } catch {
      if (turn === generation) {
        list.textContent = "日期识别暂不可用，可点击预览在服务器核对。";
        submit.disabled = false;
      }
    }
  });
})();

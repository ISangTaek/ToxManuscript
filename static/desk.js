for (const claimForm of document.querySelectorAll("[data-claim-form]")) {
  const button = claimForm.querySelector("button");
  const status = claimForm.querySelector("[data-claim-status]");
  claimForm.addEventListener("submit", async event => {
    event.preventDefault();
    button.disabled = true;
    status.hidden = false;
    status.textContent = "正在准备 Word 文件……";
    try {
      const response = await fetch(claimForm.getAttribute("action") || window.location.href, {
        method: "POST", body: new FormData(claimForm), headers: { "Accept": "application/json" }
      });
      if (response.redirected) {
        window.location.assign(response.url);
        return;
      }
      if (!response.ok) {
        const error = response.headers.get("Content-Type")?.includes("application/json")
          ? (await response.json()).error : null;
        throw new Error(error || "下载失败，请刷新页面后重试。");
      }
      const disposition = response.headers.get("Content-Disposition") || "";
      const encodedName = disposition.match(/filename\*=utf-8''([^;]+)/i);
      const quotedName = disposition.match(/filename="((?:\\.|[^"\\])*)"/i);
      const link = document.createElement("a");
      link.download = encodedName ? decodeURIComponent(encodedName[1])
        : quotedName ? quotedName[1].replace(/\\(.)/g, "$1") : "稿件.docx";
      const blob = await response.blob();
      if (!crypto.subtle) throw new Error("请通过受信任的 HTTPS 连接下载并登记发表。");
      const bytes = await crypto.subtle.digest("SHA-256", await blob.arrayBuffer());
      const proof = new FormData(claimForm);
      proof.set("action", "complete_download");
      proof.set("receipt", response.headers.get("X-Claim") || "");
      proof.set("digest", Array.from(new Uint8Array(bytes), n => n.toString(16).padStart(2, "0")).join(""));
      link.href = URL.createObjectURL(blob);
      document.body.append(link);
      link.click();
      link.remove();
      status.textContent = "正在核对文件并登记发表……";
      const done = await fetch(claimForm.getAttribute("action"), {method:"POST", body:proof, headers:{"Accept":"application/json"}});
      if (!done.headers.get("Content-Type")?.includes("application/json")) throw new Error("登记响应异常，请刷新核对发表状态。");
      const result = await done.json();
      if (!result.ok) throw new Error(result.error || "请刷新核对发表状态。");
      window.location.reload();
    } catch (error) {
      status.textContent = error.message || "下载失败，请重试。";
      button.disabled = false;
    }
  });
}

const announcementBoard = document.querySelector("[data-announcement-board]");
if (announcementBoard) {
  const slides = [...announcementBoard.querySelectorAll("[data-announcement-slide]")];
  if (slides.length > 1) {
    const controls = announcementBoard.querySelector("[data-announcement-controls]");
    const position = controls.querySelector("[data-announcement-position]");
    const toggle = controls.querySelector("[data-announcement-toggle]");
    let current = 0;
    let playing = !window.matchMedia("(prefers-reduced-motion: reduce)").matches;

    function showSlide(index) {
      current = (index + slides.length) % slides.length;
      slides.forEach((slide, i) => { slide.hidden = i !== current; });
      position.textContent = (current + 1) + " / " + slides.length;
    }
    function updateToggle() {
      toggle.textContent = playing ? "暂停轮播" : "继续轮播";
    }
    controls.hidden = false;
    showSlide(0);
    updateToggle();
    controls.querySelectorAll("[data-announcement-step]").forEach(button => {
      button.addEventListener("click", () => showSlide(current + Number(button.dataset.announcementStep)));
    });
    toggle.addEventListener("click", () => {
      playing = !playing;
      updateToggle();
    });
    window.setInterval(() => {
      if (playing && !document.hidden && !announcementBoard.matches(":hover, :focus-within")) {
        showSlide(current + 1);
      }
    }, 8000);
  }
}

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
  window.setTimeout(() => {
    if (mailCollection.open && done.disabled) {
      done.disabled = false;
      done.textContent = "后台继续收件，稍后查看";
    }
  }, 30000);
  mailCollection.addEventListener("close", () => {
    if (done.textContent.includes("后台继续")) mailCollection.remove();
    else window.location.reload();
  });
  async function checkMailCollection() {
    if (!mailCollection.open) return;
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
          done.textContent = "返回稿件库";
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

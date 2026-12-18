/* Shared dock 1.0 — adapted from Crowniq 1.3.0 useDockPosition. */
(function () {
  'use strict';
  function dockTop(viewportHeight, offsetTop, dockHeight, gap = 12) {
    return Math.max(offsetTop, offsetTop + viewportHeight - dockHeight - gap);
  }
  const dock = document.querySelector('.shared-dock');
  if (!dock) return;
  const viewport = window.visualViewport;
  let frame = 0;
  const update = () => {
    cancelAnimationFrame(frame);
    frame = requestAnimationFrame(() => {
      const height = dock.getBoundingClientRect().height;
      if (!height) return;
      const top = dockTop(viewport?.height ?? window.innerHeight,
                          viewport?.offsetTop ?? 0, height);
      dock.style.setProperty('--dock-top', `${top}px`);
      document.documentElement.style.setProperty('--shared-dock-height', `${height}px`);
    });
  };
  const observer = typeof ResizeObserver === 'function' ? new ResizeObserver(update) : null;
  observer?.observe(dock);
  viewport?.addEventListener('resize', update);
  viewport?.addEventListener('scroll', update);
  window.addEventListener('resize', update);
  window.addEventListener('pageshow', update);
  update();
})();
document.querySelectorAll("form[data-autosubmit] select").forEach((select) => {
  select.addEventListener("change", () => select.form.submit());
});

function installReadPanel() {
  const button = document.querySelector("[data-read-start]");
  const panel = document.querySelector("[data-read-panel]");
  if (!button || !panel) return;

  const progressBox = panel.querySelector("[data-read-progress]");
  const message = panel.querySelector("[data-read-message]");
  const percent = panel.querySelector("[data-read-percent]");
  const bar = panel.querySelector("[data-read-bar]");
  const result = panel.querySelector("[data-read-result]");
  const token = document.querySelector('meta[name="termumeter-action-token"]')?.content || "";
  let timer = 0;

  const render = (state) => {
    const progress = Math.max(0, Math.min(100, Number(state.progress || 0)));
    progressBox.hidden = state.state === "idle";
    message.textContent = state.message || "";
    percent.textContent = `${progress}%`;
    bar.style.width = `${progress}%`;
    button.disabled = state.state === "running";
    button.textContent = state.state === "running" ? (button.dataset.labelRunning || "Reading …") : (button.dataset.labelIdle || "Read now");
    result.textContent = "";

    if (state.state === "done") {
      const parts = [];
      if (state.value) parts.push(state.value);
      if (state.protocol) parts.push(String(state.protocol).toUpperCase());
      if (state.read_at) parts.push(state.read_at.replace("T", " "));
      const text = parts.join(" · ");
      if (state.meter_id) {
        const link = document.createElement("a");
        link.href = `/meter/overview?id=${encodeURIComponent(state.meter_id)}`;
        const refresh = progressBox.dataset.refresh || "Refresh dashboard";
        link.textContent = text ? `${text} · ${refresh}` : refresh;
        const edit = document.createElement("a");
        edit.href = `/meter/name?id=${encodeURIComponent(state.meter_id)}`;
        edit.textContent = progressBox.dataset.nameLabel;
        result.append(link, document.createTextNode(" · "), edit);
      } else {
        result.textContent = text;
      }
    } else if (state.state === "error") {
      result.textContent = progressBox.dataset.checkTermux || "Check the Termux output.";
    }
  };

  const poll = async () => {
    try {
      const response = await fetch("/api/read/status", { cache: "no-store" });
      const state = await response.json();
      render(state);
      if (state.state === "running") {
        timer = window.setTimeout(poll, 450);
      }
    } catch (_) {
      timer = window.setTimeout(poll, 900);
    }
  };

  button.addEventListener("click", async () => {
    window.clearTimeout(timer);
    progressBox.hidden = false;
    message.textContent = progressBox.dataset.starting || "Starting reading …";
    percent.textContent = "2%";
    bar.style.width = "2%";
    button.disabled = true;
    result.textContent = "";
    try {
      const response = await fetch("/api/read/start", {
        method: "POST",
        headers: { "X-TermuMeter-Action": token },
        body: "",
      });
      const state = await response.json();
      render(state);
      poll();
    } catch (_) {
      message.textContent = progressBox.dataset.serverError || "Server unavailable.";
      result.textContent = progressBox.dataset.checkServer || "Check the Web server in Termux.";
      button.disabled = false;
    }
  });

  poll();
}

installReadPanel();

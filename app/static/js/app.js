/* AgentMesh — dependency-free web app helpers. */

(function () {
  "use strict";

  const toastRoot = document.getElementById("toast-root");

  // Theme: follow the OS until the user makes an explicit choice.
  const themeButtons = document.querySelectorAll("[data-theme-toggle]");
  const darkQuery = window.matchMedia("(prefers-color-scheme: dark)");
  let storedTheme = null;
  try {
    storedTheme = window.localStorage.getItem("agentmesh-theme");
  } catch (error) {
    console.warn("Theme preference unavailable:", error);
  }
  if (storedTheme === "light" || storedTheme === "dark") {
    document.documentElement.dataset.theme = storedTheme;
  }

  function isDarkTheme() {
    const chosen = document.documentElement.dataset.theme;
    return chosen === "dark" || (!chosen && darkQuery.matches);
  }

  function syncThemeButtons() {
    const dark = isDarkTheme();
    themeButtons.forEach((button) => {
      const moon = button.querySelector('[data-icon="moon"]');
      const sun = button.querySelector('[data-icon="sun"]');
      if (moon) {
        if (dark) moon.setAttribute("hidden", "");
        else moon.removeAttribute("hidden");
      }
      if (sun) {
        if (dark) sun.removeAttribute("hidden");
        else sun.setAttribute("hidden", "");
      }
      const label = dark ? "Switch to light theme" : "Switch to dark theme";
      button.setAttribute("aria-label", label);
      button.setAttribute("aria-pressed", dark ? "true" : "false");
      button.title = label;
    });
  }

  themeButtons.forEach((button) => {
    button.addEventListener("click", () => {
      const next = isDarkTheme() ? "light" : "dark";
      document.documentElement.dataset.theme = next;
      try {
        window.localStorage.setItem("agentmesh-theme", next);
      } catch (error) {
        console.warn("Theme preference unavailable:", error);
      }
      syncThemeButtons();
    });
  });
  if (darkQuery.addEventListener) darkQuery.addEventListener("change", syncThemeButtons);
  syncThemeButtons();

  function showToast(message, type = "success", duration = 3000) {
    if (!toastRoot) return;
    const node = document.createElement("div");
    node.className = "toast toast-" + type;
    node.dataset.type = type;
    node.setAttribute("role", type === "error" ? "alert" : "status");
    node.textContent = message;
    toastRoot.appendChild(node);
    window.setTimeout(() => {
      node.classList.add("is-leaving");
      window.setTimeout(() => node.remove(), 220);
    }, duration);
  }

  function fallbackCopy(text) {
    const area = document.createElement("textarea");
    area.value = text;
    area.setAttribute("readonly", "");
    area.className = "copy-helper";
    document.body.appendChild(area);
    area.select();
    const ok = document.execCommand("copy");
    area.remove();
    return ok;
  }

  async function copyText(text, trigger) {
    if (!text) {
      showToast("Nothing to copy.", "error");
      return false;
    }
    try {
      if (navigator.clipboard && window.isSecureContext) {
        await navigator.clipboard.writeText(text);
      } else if (!fallbackCopy(text)) {
        throw new Error("copy failed");
      }
      if (trigger) {
        trigger.classList.add("is-copied");
        window.setTimeout(() => trigger.classList.remove("is-copied"), 900);
      }
      const label = trigger && trigger.dataset.copyLabel ? trigger.dataset.copyLabel : "Copied to clipboard.";
      showToast(label, "success");
      return true;
    } catch (error) {
      console.error(error);
      showToast("Clipboard unavailable. Select and copy manually.", "error");
      return false;
    }
  }

  document.addEventListener("click", (event) => {
    const target = event.target.closest("[data-copy]");
    if (!target) return;
    event.preventDefault();
    copyText(target.dataset.copy || "", target);
  });

  document.addEventListener("click", (event) => {
    const toggle = event.target.closest("[data-password-toggle]");
    if (!toggle) return;
    const input = toggle.parentElement && toggle.parentElement.querySelector("input");
    if (!input) return;
    const showing = input.type === "password";
    input.type = showing ? "text" : "password";
    toggle.setAttribute("aria-pressed", showing ? "true" : "false");
    toggle.setAttribute("aria-label", showing ? "Hide password" : "Show password");
    input.focus();
  });

  // Accessible confirmation dialog for destructive actions.
  function confirmAction(message) {
    return new Promise((resolve) => {
      const backdrop = document.createElement("div");
      backdrop.className = "dialog-backdrop";
      const dialog = document.createElement("div");
      dialog.className = "confirm-dialog";
      dialog.setAttribute("role", "dialog");
      dialog.setAttribute("aria-modal", "true");
      dialog.setAttribute("aria-labelledby", "confirm-title");
      const heading = document.createElement("h2");
      heading.id = "confirm-title";
      heading.textContent = "Please confirm";
      const body = document.createElement("p");
      body.textContent = message;
      const actions = document.createElement("div");
      actions.className = "dialog-actions";
      const cancel = document.createElement("button");
      cancel.type = "button";
      cancel.className = "btn";
      cancel.textContent = "Cancel";
      const accept = document.createElement("button");
      accept.type = "button";
      accept.className = "btn btn-danger";
      accept.textContent = "Confirm";
      actions.append(cancel, accept);
      dialog.append(heading, body, actions);
      backdrop.appendChild(dialog);
      document.body.appendChild(backdrop);
      document.body.style.overflow = "hidden";

      let settled = false;
      const finish = (value) => {
        if (settled) return;
        settled = true;
        document.removeEventListener("keydown", onKey);
        backdrop.remove();
        document.body.style.overflow = "";
        resolve(value);
      };
      const onKey = (event) => {
        if (event.key === "Escape") finish(false);
        if (event.key === "Enter" && document.activeElement === accept) finish(true);
      };
      document.addEventListener("keydown", onKey);
      cancel.addEventListener("click", () => finish(false));
      accept.addEventListener("click", () => finish(true));
      backdrop.addEventListener("click", (event) => {
        if (event.target === backdrop) finish(false);
      });
      cancel.focus();
    });
  }

  document.addEventListener("submit", async (event) => {
    const form = event.target;
    if (!(form instanceof HTMLFormElement)) return;
    const message = form.dataset.confirm;
    if (message && !form.dataset.confirmDone) {
      // Stop the native navigation before awaiting, or the dialog is torn down
      // when the form submits.
      event.preventDefault();
      const ok = await confirmAction(message);
      if (!ok) return;
      form.dataset.confirmDone = "1";
      form.requestSubmit();
      return;
    }
    if (form.dataset.async !== undefined) {
      event.preventDefault();
      await runAsyncForm(form);
    }
  });

  // Menus close when you tap elsewhere or press Escape.
  const menus = document.querySelectorAll("[data-menu]");
  document.addEventListener("click", (event) => {
    const closeControl = event.target.closest("[data-menu-close]");
    if (closeControl) {
      const owner = closeControl.closest("[data-menu]");
      if (owner) {
        owner.open = false;
        const summary = owner.querySelector("summary");
        if (summary) summary.focus();
      }
      return;
    }
    menus.forEach((menu) => {
      if (!menu.open) return;
      const panel = menu.querySelector(".more-panel");
      const summary = menu.querySelector("summary");
      const inside = (panel && panel.contains(event.target)) ||
        (summary && summary.contains(event.target));
      // A click on the details element itself is the generated backdrop.
      if (!inside || event.target === menu) menu.open = false;
    });
    const selector = document.querySelector("[data-project-selector]");
    if (selector && !selector.contains(event.target)) {
      const menu = selector.querySelector("[data-project-menu]");
      if (menu) menu.hidden = true;
      const button = selector.querySelector("[data-project-toggle]");
      if (button) button.setAttribute("aria-expanded", "false");
    }
  });
  document.addEventListener("keydown", (event) => {
    if (event.key === "Escape") {
      menus.forEach((menu) => { menu.open = false; });
      const menu = document.querySelector("[data-project-menu]");
      if (menu) menu.hidden = true;
    }
  });

  // Project selector: switch the active workspace, keeping the user's page.
  const projectToggle = document.querySelector("[data-project-toggle]");
  if (projectToggle) {
    projectToggle.addEventListener("click", () => {
      const menu = document.querySelector("[data-project-menu]");
      if (!menu) return;
      menu.hidden = !menu.hidden;
      projectToggle.setAttribute("aria-expanded", menu.hidden ? "false" : "true");
      if (!menu.hidden) {
        const current = menu.querySelector('[aria-selected="true"]') || menu.querySelector("a");
        if (current) current.focus();
      }
    });
  }
  document.addEventListener("click", async (event) => {
    const option = event.target.closest("[data-project-option]");
    if (!option) return;
    event.preventDefault();
    const url = option.dataset.projectOption;
    const token = (document.querySelector('meta[name="csrf-token"]') || {}).content || "";
    try {
      const response = await fetch(url, {
        method: "POST",
        credentials: "same-origin",
        headers: { "Content-Type": "application/x-www-form-urlencoded" },
        body: new URLSearchParams({ csrf_token: token }),
      });
      if (!response.ok && response.status !== 303) throw new Error("Project switch failed");
      const next = new URL(window.location.href);
      next.searchParams.set("switched", "1");
      window.location.assign(next.toString());
    } catch (error) {
      console.error(error);
      showToast("Could not switch project. Try again.", "error");
    }
  });

  if (projectToggle) {
    document.querySelectorAll("[data-project-menu] .project-option").forEach((option) => {
      option.setAttribute("role", "option");
    });
  }

  // "Full access" is mutually exclusive with granular capability scopes.
  document.addEventListener("change", (event) => {
    const input = event.target;
    if (!(input instanceof HTMLInputElement) || input.name !== "scopes") return;
    if (input.value === "*") {
      if (input.checked) {
        document.querySelectorAll('input[name="scopes"]:not([value="*"])').forEach((other) => {
          other.checked = false;
        });
      }
    } else if (input.checked) {
      const fullAccess = document.querySelector('input[name="scopes"][value="*"]');
      if (fullAccess) fullAccess.checked = false;
    }
  });

  document.querySelectorAll("[data-file-input]").forEach((input) => {
    input.addEventListener("change", () => {
      const file = input.files && input.files[0];
      const label = input.closest(".file-drop")?.querySelector(".file-name");
      if (label) {
        label.textContent = file ? file.name : "Choose a file";
      }
    });
  });

  document.querySelectorAll("[data-flash]").forEach((node) => {
    window.setTimeout(() => {
      node.classList.add("is-leaving");
      window.setTimeout(() => node.remove(), 220);
    }, 6200);
  });

  // ── Search & filter ──────────────────────────────────────────────────────
  function applyFilters(scope) {
    const search = scope.querySelector("[data-search]");
    const term = search ? search.value.trim().toLowerCase() : "";
    const activeFilters = Array.from(scope.querySelectorAll('[data-filter][aria-pressed="true"]'))
      .map((button) => button.dataset.filter);
    const rows = scope.querySelectorAll("[data-search-row]");
    rows.forEach((row) => {
      const text = (row.dataset.searchText || row.textContent || "").toLowerCase();
      const category = row.dataset.category || "";
      const matchesTerm = !term || text.includes(term);
      const matchesFilter = !activeFilters.length || activeFilters.includes(category);
      row.hidden = !(matchesTerm && matchesFilter);
    });
    const empty = scope.querySelector("[data-search-empty]");
    if (empty) {
      const visible = Array.from(rows).filter((row) => !row.hidden).length;
      empty.hidden = visible > 0;
    }
  }
  document.addEventListener("input", (event) => {
    if (!(event.target instanceof HTMLInputElement) || !event.target.matches("[data-search]")) return;
    const scope = event.target.closest("[data-search-scope]") || document;
    applyFilters(scope);
  });
  document.addEventListener("click", (event) => {
    const chip = event.target.closest("[data-filter]");
    if (!chip) return;
    const pressed = chip.getAttribute("aria-pressed") === "true";
    chip.setAttribute("aria-pressed", pressed ? "false" : "true");
    const scope = chip.closest("[data-search-scope]") || document;
    applyFilters(scope);
  });

  // ── Async action runner (real backend calls) ─────────────────────────────
  function csrfToken() {
    const meta = document.querySelector('meta[name="csrf-token"]');
    return meta ? meta.content : "";
  }

  function textNode(tag, text, className) {
    const node = document.createElement(tag);
    node.textContent = text;
    if (className) node.className = className;
    return node;
  }

  function showLoading(container) {
    if (!container) return;
    container.innerHTML = "";
    const skeleton = document.createElement("div");
    skeleton.className = "skeleton";
    skeleton.style.height = "84px";
    container.appendChild(skeleton);
  }

  function renderOutput(container, data) {
    container.innerHTML = "";
    if (!data || typeof data !== "object") {
      container.appendChild(textNode("pre", String(data ?? ""), "output-body"));
      return;
    }
    const message = data.error && typeof data.error === "object" ? data.error.message : data.detail;
    if (message) {
      const box = document.createElement("div");
      box.className = "error-state";
      box.appendChild(textNode("strong", "The operation could not be completed"));
      box.appendChild(textNode("span", String(message)));
      container.appendChild(box);
      return;
    }
    if (Array.isArray(data.results)) {
      const summary = document.createElement("p");
      summary.className = "hint";
      summary.textContent = data.task_count + " tasks · " + data.succeeded + " succeeded · " +
        data.failed + " failed · " + (Number(data.duration_ms || 0) / 1000).toFixed(2) + " s total";
      container.appendChild(summary);
      const wrap = document.createElement("div");
      wrap.className = "table-wrap";
      const table = document.createElement("table");
      table.className = "data-table";
      table.innerHTML = "<caption class='sr-only'>Individual orchestration results</caption>" +
        "<thead><tr><th scope='col'>Task</th><th scope='col'>Sandbox</th><th scope='col'>Status</th>" +
        "<th scope='col'>Exit</th><th scope='col'>Duration</th><th scope='col'>Details</th></tr></thead>";
      const tbody = document.createElement("tbody");
      data.results.forEach((item) => {
        const tr = document.createElement("tr");
        const cells = [
          ["Task", item.name || "#" + (item.index + 1)],
          ["Sandbox", item.sandbox_id || "—"],
          ["Status", item.status || "—"],
          ["Exit", item.result?.exit_code ?? "—"],
          ["Duration", item.duration_ms !== undefined ? (Number(item.duration_ms) / 1000).toFixed(2) + " s" : "—"],
          ["Details", item.error || (item.result && (item.result.stdout || item.result.bytes_written || item.result.size_bytes)) || "—"],
        ];
        cells.forEach(([label, value]) => {
          const td = document.createElement("td");
          td.dataset.label = label;
          td.textContent = String(value).slice(0, 240);
          tr.appendChild(td);
        });
        tbody.appendChild(tr);
      });
      table.appendChild(tbody);
      wrap.appendChild(table);
      container.appendChild(wrap);
      return;
    }
    const hasStreams = Object.prototype.hasOwnProperty.call(data, "stdout") ||
      Object.prototype.hasOwnProperty.call(data, "stderr");
    if (hasStreams) {
      const panel = document.createElement("div");
      panel.className = "output-panel";
      const head = document.createElement("div");
      head.className = "output-head";
      head.appendChild(textNode("strong", "Execution output"));
      const tabs = document.createElement("div");
      tabs.className = "output-tabs";
      const streams = [["stdout", "Stdout"], ["stderr", "Stderr"]];
      const bodies = {};
      streams.forEach(([key, label], index) => {
        const tab = document.createElement("button");
        tab.type = "button";
        tab.className = "output-tab";
        tab.setAttribute("aria-selected", index === 0 ? "true" : "false");
        tab.textContent = label;
        const body = textNode("pre", data[key] || "(empty)", "output-body");
        body.hidden = index !== 0;
        bodies[key] = body;
        tab.addEventListener("click", () => {
          Object.values(bodies).forEach((node) => { node.hidden = true; });
          body.hidden = false;
          tabs.querySelectorAll(".output-tab").forEach((node) => node.setAttribute("aria-selected", "false"));
          tab.setAttribute("aria-selected", "true");
        });
        tabs.appendChild(tab);
      });
      head.appendChild(tabs);
      panel.appendChild(head);
      Object.values(bodies).forEach((node) => panel.appendChild(node));
      const meta = document.createElement("div");
      meta.className = "output-meta";
      const exit = data.exit_code === undefined || data.exit_code === null ? "—" : String(data.exit_code);
      const labels = [
        ["Exit code", exit],
        ["Duration", data.duration_ms !== undefined ? (Number(data.duration_ms) / 1000).toFixed(2) + " s" : "—"],
        ["Wake/retry", data.woke ? "Sandbox was resumed" : "Not needed"],
      ];
      labels.forEach(([label, value]) => {
        const badge = textNode("span", label + ": " + value, "status-label");
        meta.appendChild(badge);
      });
      panel.appendChild(meta);
      container.appendChild(panel);
      if (data.task_id) {
        container.appendChild(textNode("p", "Saved as task " + data.task_id + ". Full history is on the Overview page.", "hint"));
      }
    } else {
      const panel = document.createElement("div");
      panel.className = "code-panel";
      panel.appendChild(textNode("div", "Result", "code-panel-head"));
      panel.appendChild(textNode("pre", JSON.stringify(data, null, 2), ""));
      container.appendChild(panel);
    }
  }

  function advanceStepper(name, current) {
    const stepper = document.querySelector('[data-stepper="' + name + '"]');
    if (!stepper) return;
    const steps = stepper.querySelectorAll("[data-step]");
    steps.forEach((step, index) => {
      if (index < current) step.dataset.state = "done";
      else if (index === current + 1) step.dataset.state = "current";
      else step.dataset.state = "todo";
    });
  }

  async function runAsyncForm(form) {
    const target = document.querySelector(form.dataset.asyncTarget || "[data-action-result]");
    const button = form.querySelector('[type="submit"]');
    if (button) button.disabled = true;
    showLoading(target);
    const url = form.action || window.location.href;
    try {
      const response = await fetch(url, {
        method: "POST",
        credentials: "same-origin",
        headers: {
          "Content-Type": "application/json",
          "X-CSRF-Token": csrfToken(),
        },
        body: JSON.stringify(collectForm(form)),
      });
      let data;
      try { data = await response.json(); }
      catch (error) { data = { error: { message: "The server returned an unexpected response." } }; }
      if (!response.ok) {
        const message = data.error?.message || data.detail || "Request failed (" + response.status + ")";
        showToast(message, "error");
        if (target) renderOutput(target, { error: { message } });
      } else {
        if (target) renderOutput(target, data);
        if (form.dataset.step) advanceStepper(form.dataset.stepper || "", Number(form.dataset.step));
        showToast(form.dataset.success || "Operation completed.", "success");
      }
      return data;
    } catch (error) {
      console.error(error);
      showToast("Could not reach AgentMesh. Check your connection.", "error");
      if (target) renderOutput(target, { error: { message: "Network error. Try again." } });
    } finally {
      if (button) button.disabled = false;
    }
  }

  function setPath(target, path, value) {
    const parts = String(path).replace(/\[(\d+)\]/g, ".$1").split(".").filter(Boolean);
    let cursor = target;
    parts.forEach((part, index) => {
      const last = index === parts.length - 1;
      if (last) {
        cursor[part] = value;
      } else {
        if (!cursor[part] || typeof cursor[part] !== "object") {
          cursor[part] = /^\d+$/.test(parts[index + 1]) ? [] : {};
        }
        cursor = cursor[part];
      }
    });
  }

  function collectForm(form) {
    const data = {};
    // Repeatable item groups (orchestration tasks, package lists, etc.).
    form.querySelectorAll("[data-collect]").forEach((group) => {
      const name = group.dataset.collect;
      data[name] = Array.from(group.querySelectorAll("[data-collect-item]"))
        .map((row) => {
          const item = {};
          row.querySelectorAll("[data-field]").forEach((field) => {
            const key = field.dataset.field;
            let value = field.type === "checkbox" ? field.checked : field.value;
            if (field.dataset.fieldType === "number") value = Number(value);
            if (field.dataset.fieldType === "json" && value) {
              try { value = JSON.parse(value); } catch (error) { value = {}; }
            }
            item[key] = value;
          });
          return item;
        })
        .filter((item) => Object.values(item).some((value) => value !== "" && value !== null));
    });
    const fields = new FormData(form);
    fields.forEach((value, key) => {
      if (key === "csrf_token") return;
      if (key.startsWith("raw-json:")) {
        try { setPath(data, key.slice(9), JSON.parse(value || "{}")); }
        catch (error) { console.warn("Invalid JSON field", key, error); }
        return;
      }
      if (key.startsWith("json:")) {
        if (value === "") return;
        try { setPath(data, key.slice(5), JSON.parse(value)); }
        catch (error) { console.warn("Invalid JSON field", key, error); }
        return;
      }
      if (key.endsWith("[]")) {
        const name = key.slice(0, -2);
        if (!Array.isArray(data[name])) data[name] = [];
        data[name].push(value);
        return;
      }
      if (Object.prototype.hasOwnProperty.call(data, key)) {
        if (!Array.isArray(data[key])) data[key] = [data[key]];
        data[key].push(value);
      } else {
        data[key] = value;
      }
    });

    // Package workflow forms share one target/package selector.
    if (form.matches("[data-package-form]")) {
      const globalSandbox = document.querySelector("[data-package-sandbox]");
      const globalManager = document.querySelector("[data-package-manager]");
      if (!data.sandbox_id && globalSandbox && globalSandbox.value) data.sandbox_id = globalSandbox.value;
      if (!data.manager && globalManager && globalManager.value) data.manager = globalManager.value;
      const list = document.querySelector("#package-list");
      if (list && !data.packages) {
        data.packages = Array.from(list.querySelectorAll("[data-collect-item]"))
          .map((row) => {
            const item = {};
            row.querySelectorAll("[data-field]").forEach((field) => {
              const value = field.value.trim();
              if (value) item[field.dataset.field] = value;
            });
            return item;
          })
          .filter((item) => item.name);
      }
      const target = {};
      document.querySelectorAll("[data-target-field]").forEach((field) => {
        if (field.value.trim()) target[field.dataset.targetField] = field.value.trim();
      });
      if (target.os && target.arch) data.target = target;
    }
    return data;
  }

  document.addEventListener("click", async (event) => {
    const button = event.target.closest("[data-action-url]");
    if (!button) return;
    event.preventDefault();
    const url = button.dataset.actionUrl;
    const target = document.querySelector(button.dataset.actionTarget || "[data-action-result]");
    const body = button.dataset.actionBody ? JSON.parse(button.dataset.actionBody) : {};
    if (button.dataset.confirmAction) {
      const ok = await confirmAction(button.dataset.confirmAction);
      if (!ok) return;
    }
    if (button.disabled) return;
    button.disabled = true;
    showLoading(target);
    try {
      const response = await fetch(url, {
        method: "POST",
        credentials: "same-origin",
        headers: { "Content-Type": "application/json", "X-CSRF-Token": csrfToken() },
        body: JSON.stringify(body),
      });
      let data;
      try { data = await response.json(); }
      catch (error) { data = { error: { message: "Unexpected server response." } }; }
      if (target) renderOutput(target, response.ok ? data : { error: { message: data.detail || data.error?.message || "Request failed" } });
      if (response.ok) {
        if (button.matches("button.switch")) {
          const on = button.classList.toggle("is-on");
          button.setAttribute("aria-checked", on ? "true" : "false");
          if (button.getAttribute("aria-label")) {
            button.setAttribute("aria-label", button.getAttribute("aria-label").replace(/(enabled|disabled)$/, on ? "enabled" : "disabled"));
          }
        }
        if (button.dataset.step !== undefined && button.dataset.stepper) {
          advanceStepper(button.dataset.stepper, Number(button.dataset.step));
        }
        showToast(button.dataset.success || "Operation completed.", "success");
      } else {
        showToast(data.detail || data.error?.message || "Operation failed.", "error");
      }
    } catch (error) {
      console.error(error);
      showToast("Could not reach AgentMesh.", "error");
    } finally {
      button.disabled = false;
    }
  });

  // Parallel orchestration: warn when task text implies ordering dependencies.
  function updateDependencyWarning() {
    const warning = document.querySelector("[data-dependent-warning]");
    if (!warning) return;
    const form = warning.closest("form") || warning.parentElement?.querySelector("form[data-async]");
    if (!form) return;
    const text = Array.from(form.querySelectorAll("[data-field='name'], [data-field='command']"))
      .map((field) => field.value.toLowerCase())
      .join(" ");
    const dependent = /\b(depend|depends|dependent|after|wait for|requires?|then)\b/.test(text);
    warning.hidden = !dependent;
  }
  document.addEventListener("input", (event) => {
    if (event.target.matches("[data-field='name'], [data-field='command']")) updateDependencyWarning();
  });
  document.addEventListener("change", (event) => {
    if (event.target.matches("[data-field='name'], [data-field='command']")) updateDependencyWarning();
  });

  // Repeatable form item rows.
  document.addEventListener("click", (event) => {
    const add = event.target.closest("[data-add-item]");
    if (add) {
      const group = document.querySelector(add.dataset.addItem);
      const template = group && group.querySelector("template");
      if (template) {
        const row = template.content.cloneNode(true);
        if (group.contains(add)) group.insertBefore(row, add);
        else group.appendChild(row);
        applyFilters(group.closest("[data-search-scope]") || document);
      }
      return;
    }
    const remove = event.target.closest("[data-remove-item]");
    if (remove) {
      const row = remove.closest("[data-collect-item]");
      if (row) row.remove();
    }
  });

  // ── Polling with visible error/retry state ───────────────────────────────
  document.querySelectorAll("[data-poll-url]").forEach((node) => {
    const url = node.dataset.pollUrl;
    const interval = Number(node.dataset.pollInterval || 5000);
    if (!url || interval < 1000) return;
    let busy = false;

    const tick = async () => {
      if (document.hidden || busy || !document.body.contains(node)) return;
      busy = true;
      try {
        const response = await fetch(url, {
          headers: { "X-Requested-With": "fetch" },
          credentials: "same-origin",
        });
        if (response.ok) {
          node.innerHTML = await response.text();
        } else if (!node.querySelector("[data-poll-error]")) {
          node.insertAdjacentHTML(
            "afterbegin",
            '<div class="error-state" data-poll-error><strong>Live update paused</strong>' +
            '<span>Reconnecting automatically. You can still use all controls.</span></div>'
          );
        }
      } catch (error) {
        console.error(error);
      } finally {
        busy = false;
      }
    };

    window.setInterval(tick, interval);
  });

  // Expose a small API for page-specific enhancement without inline scripts.
  window.AgentMesh = {
    toast: showToast,
    confirm: confirmAction,
    output: renderOutput,
    filters: applyFilters,
  };
})();

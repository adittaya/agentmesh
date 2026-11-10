/* Static site shim for the Sandbox Commander dashboard.
 *
 * Static preview only; no backend is connected. This file provides local-only
 * interactivity for the snapshot. No network requests are made and no real
 * keys or files are created.
 */

(function () {
  "use strict";

  const toastRoot = document.getElementById("toast-root");

  function toast(message, type) {
    if (!toastRoot) {
      console.info(message);
      return;
    }
    const node = document.createElement("div");
    node.className = "toast";
    node.dataset.type = type || "info";
    node.setAttribute("role", "status");
    node.textContent = message;
    toastRoot.appendChild(node);
    window.setTimeout(() => {
      node.classList.add("is-leaving");
      window.setTimeout(() => node.remove(), 220);
    }, 3400);
  }

  function formPath(form) {
    try {
      return new URL(form.action, window.location.href).pathname;
    } catch (_error) {
      return "";
    }
  }

  function closeDetails(form) {
    const details = form.closest("details");
    if (details) details.removeAttribute("open");
  }

  function articleFor(form) {
    return form.closest("article");
  }

  function setDot(article, status) {
    const dot = article?.querySelector(".status-dot");
    if (!dot) return;
    dot.classList.remove("status-active", "status-sleeping", "status-error");
    dot.classList.add(`status-${status}`);
  }

  function setBadge(article, status) {
    const badge = article?.querySelector(".badge");
    if (!badge) return;
    badge.className = `badge badge-${status}`;
    badge.textContent = status;
  }

  function addSandbox(form) {
    const data = new FormData(form);
    const name = String(data.get("name") || "Demo sandbox").trim();
    const sandboxId = String(data.get("csb_sandbox_id") || "demo-sandbox").trim();
    const section = document.querySelector("#sandboxes");
    let list = section?.querySelector(".list");
    if (section && !list) {
      list = document.createElement("div");
      list.className = "list";
      section.appendChild(list);
    }
    section?.querySelector(".empty")?.remove();

    if (list) {
      const item = document.createElement("article");
      item.className = "list-item";
      const main = document.createElement("div");
      main.className = "list-main";
      const dot = document.createElement("span");
      dot.className = "status-dot status-active";
      const copy = document.createElement("div");
      const heading = document.createElement("strong");
      heading.textContent = name;
      const code = document.createElement("code");
      code.textContent = sandboxId;
      const meta = document.createElement("div");
      meta.className = "list-meta";
      const status = document.createElement("span");
      status.textContent = "active";
      const added = document.createElement("span");
      added.textContent = "added just now (demo)";
      meta.append(status, added);
      copy.append(heading, code, meta);
      main.append(dot, copy);
      item.append(main);
      list.prepend(item);
    }

    const fleet = document.querySelector(".stat-grid .stat strong");
    if (fleet) fleet.textContent = String(Number(fleet.textContent || 0) + 1);
    closeDetails(form);
    form.reset();
    toast(`Demo: “${name}” added locally. The real app stores credentials on the server.`, "success");
  }

  function editSandbox(form) {
    const item = articleFor(form);
    const data = new FormData(form);
    const name = String(data.get("name") || "").trim();
    const sandboxId = String(data.get("csb_sandbox_id") || "").trim();
    if (item) {
      const heading = item.querySelector(".list-main strong");
      const code = item.querySelector(".list-main code");
      if (heading) heading.textContent = name;
      if (code) code.textContent = sandboxId;
    }
    closeDetails(form);
    toast("Demo: sandbox profile updated locally.", "success");
  }

  function removeItem(form, message) {
    articleFor(form)?.remove();
    closeDetails(form);
    toast(message, "success");
  }

  function setSandboxState(form, state) {
    const item = articleFor(form);
    setDot(item, state);
    const label = item?.querySelector(".list-meta span");
    if (label) label.textContent = state;
    toast(`Demo: sandbox marked ${state}.`, "success");
  }

  function revokeKey(form) {
    const item = articleFor(form);
    setDot(item, "error");
    setBadge(item, "revoked");
    item?.querySelectorAll("button[data-copy], form").forEach((node) => node.remove());
    const actions = item?.querySelector(".list-actions");
    if (actions) {
      const note = document.createElement("span");
      note.className = "hint";
      note.textContent = "Revoked in demo";
      actions.appendChild(note);
    }
    toast("Demo: key revoked locally. The real app invalidates it immediately.", "success");
  }

  function uploadFile(form) {
    const input = form.querySelector('input[type="file"]');
    const file = input?.files?.[0];
    const label = form.querySelector(".file-name");
    if (label) label.textContent = "Tap to choose a file";
    form.reset();
    toast(
      file
        ? `Demo: “${file.name}” was not uploaded. This preview does not store real files.`
        : "Demo: this preview does not store real files.",
      "info",
    );
  }

  document.addEventListener("submit", (event) => {
    const form = event.target;
    if (!(form instanceof HTMLFormElement)) return;
    if (event.defaultPrevented) return;

    const action = formPath(form);
    if (!action.startsWith("/dashboard/")) return;
    event.preventDefault();

    if (action === "/dashboard/sandbox") {
      addSandbox(form);
      return;
    }
    if (action.endsWith("/edit")) {
      editSandbox(form);
      return;
    }
    if (action.endsWith("/delete") && action.includes("/sandbox/")) {
      removeItem(form, "Demo: sandbox profile removed locally.");
      return;
    }
    if (action.endsWith("/refresh")) {
      toast("Demo: status checked. The bridge is online in the connected backend.", "info");
      return;
    }
    if (action.endsWith("/resume")) {
      setSandboxState(form, "active");
      return;
    }
    if (action.endsWith("/hibernate")) {
      setSandboxState(form, "sleeping");
      return;
    }
    if (action.endsWith("/revoke")) {
      revokeKey(form);
      return;
    }
    if (action === "/dashboard/files/upload") {
      uploadFile(form);
      return;
    }
    if (action.startsWith("/dashboard/files/")) {
      removeItem(form, "Demo: file removed locally.");
      return;
    }
    if (action.startsWith("/dashboard/keys") || action.startsWith("/dashboard/mcp")) {
      closeDetails(form);
      toast(
        "Demo: this preview does not create real keys.",
        "info",
      );
      return;
    }

    toast("Demo: action simulated in your browser.", "info");
  });

  document.addEventListener("click", (event) => {
    const link = event.target.closest?.("a[href]");
    if (!link) return;
    const href = link.getAttribute("href") || "";
    if (
      href.startsWith("/api/") ||
      href.startsWith("/dashboard/") ||
      href.includes("testserver")
    ) {
      event.preventDefault();
      toast("This route belongs to the backend, not the static preview.", "error");
    }
  });
})();

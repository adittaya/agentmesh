/* Static demo shim for the Firebase Hosting preview.
 *
 * The real application is server-rendered and stateful. This file keeps the
 * published snapshot interactive by simulating dashboard mutations in the
 * browser. Nothing is persisted and no network requests are made.
 */
(function () {
  "use strict";

  const toast = (message, type) =>
    window.scToast ? window.scToast(message, type || "info", 3600) : console.info(message);

  const titleCase = (value) =>
    String(value || "")
      .replace(/[-_]/g, " ")
      .replace(/^\w/, (char) => char.toUpperCase());

  function statusBadge(status) {
    const base =
      "inline-flex items-center gap-1.5 rounded-full border px-2 py-0.5 font-mono text-[9px] uppercase tracking-wider";
    if (status === "active") {
      return `<span class="${base} border-white/25 bg-white/10 text-white"><span class="status-dot status-active"></span>active</span>`;
    }
    if (status === "sleeping") {
      return `<span class="${base} border-white/20 bg-white/5 text-neutral-300"><span class="status-dot status-sleeping"></span>sleeping</span>`;
    }
    return `<span class="${base} border-white/30 bg-transparent text-neutral-200"><span class="status-dot status-error"></span>error</span>`;
  }

  function findCard(id) {
    const form = document.querySelector(`form[action$="/${id}/refresh"]`);
    return form ? form.closest("article") : null;
  }

  function setStatus(card, status) {
    if (!card) return;
    const badge = [...card.querySelectorAll("span")].find((node) =>
      ["active", "sleeping", "error"].includes(node.textContent.trim()),
    );
    if (badge) badge.outerHTML = statusBadge(status);
    const dot = card.querySelector('[class*="rounded-full border-2"]');
    if (dot) {
      dot.classList.remove("status-active", "status-sleeping", "status-error");
      dot.classList.add(`status-${status}`);
    }
  }

  function closeModal(form) {
    const modal = form.closest(".modal-backdrop");
    if (modal) modal.style.display = "none";
  }

  function profileIdFromForm(form) {
    const match = new URL(form.action, window.location.href).pathname.match(
      /\/dashboard\/sandbox\/([^/]+)\//,
    );
    return match ? match[1] : null;
  }

  function addCard(name, sandboxId) {
    const list = document.querySelector("#sandboxes .divide-y");
    if (!list) return;
    const template = list.querySelector("article");
    if (!template) return;
    const node = template.cloneNode(true);
    const heading = node.querySelector("h3");
    if (heading) heading.textContent = name;
    const copy = node.querySelector(".copy-trigger");
    if (copy) {
      copy.dataset.copy = sandboxId;
      const label = copy.querySelector("span");
      if (label) label.textContent = sandboxId;
    }
    node.querySelectorAll("form").forEach((form) => {
      form.action = form.action.replace(/[0-9a-f-]{36}/, "demo-profile");
    });
    setStatus(node, "active");
    list.prepend(node);
  }

  document.addEventListener("submit", (event) => {
    if (!window.SC_DEMO) return;
    const form = event.target;
    if (!(form instanceof HTMLFormElement)) return;
    const path = new URL(form.action || window.location.href, window.location.href).pathname;
    if (!path.startsWith("/dashboard/")) return;

    event.preventDefault();
    const data = new FormData(form);

    if (path === "/dashboard/sandbox") {
      const name = String(data.get("name") || "demo-sandbox").trim();
      const sandboxId = String(data.get("csb_sandbox_id") || "demo-id").trim();
      addCard(name, sandboxId);
      closeModal(form);
      toast(`Demo: “${name}” added to the fleet.`, "success");
      return;
    }

    if (path.endsWith("/edit")) {
      const id = profileIdFromForm(form);
      const card = findCard(id);
      if (card) {
        const name = String(data.get("name") || "").trim();
        const sandboxId = String(data.get("csb_sandbox_id") || "").trim();
        const heading = card.querySelector("h3");
        if (heading) heading.textContent = name;
        const copy = card.querySelector(".copy-trigger");
        if (copy) {
          copy.dataset.copy = sandboxId;
          const label = copy.querySelector("span");
          if (label) label.textContent = sandboxId;
        }
      }
      closeModal(form);
      toast("Demo: sandbox profile updated.", "success");
      return;
    }

    if (path.endsWith("/delete")) {
      const id = profileIdFromForm(form);
      const card = findCard(id);
      card?.remove();
      closeModal(form);
      toast("Demo: sandbox profile deleted.", "success");
      return;
    }

    if (path.endsWith("/resume")) {
      setStatus(findCard(profileIdFromForm(form)), "active");
      toast("Demo: sandbox resumed.", "success");
      return;
    }

    if (path.endsWith("/hibernate")) {
      setStatus(findCard(profileIdFromForm(form)), "sleeping");
      toast("Demo: sandbox hibernated.", "success");
      return;
    }

    if (path.endsWith("/refresh")) {
      toast("Demo: status refreshed.", "info");
      return;
    }

    if (path.startsWith("/dashboard/files/")) {
      form.closest(".group")?.remove();
      toast("Demo: artifact removed.", "success");
      return;
    }

    toast(`${titleCase(path.split("/").pop())} is simulated in this static demo.`, "info");
  });

  document.addEventListener("click", (event) => {
    if (!window.SC_DEMO) return;
    const link = event.target.closest?.('a[href^="/api/"], a[href^="http://testserver"]');
    if (!link) return;
    event.preventDefault();
    toast("The API is not part of the static preview. Run `make dev` locally.", "error");
  });

  document.addEventListener("DOMContentLoaded", () => {
    if (!window.SC_DEMO) return;
    document.querySelectorAll("[hx-get], [hx-post], [hx-trigger]").forEach((node) => {
      node.removeAttribute("hx-get");
      node.removeAttribute("hx-post");
      node.removeAttribute("hx-trigger");
      node.removeAttribute("hx-target");
      node.removeAttribute("hx-swap");
    });
    document.querySelectorAll("[data-demo-action]").forEach((node) => {
      node.addEventListener("click", () => toast("Simulated in the static demo.", "info"));
    });
  });
})();

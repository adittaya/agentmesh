/* Static site shim for the Sandbox Commander dashboard.
 *
 * The real application runs on Render at https://sandbox-commander.onrender.com.
 * This file provides basic interactivity for the published static snapshot.
 * No network requests are made; all UI state is local to the browser.
 */

(function () {
  "use strict";

  const toast = (message, type) =>
    window.scToast ? window.scToast(message, type || "info", 2800) : console.info(message);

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
    setStatus(node, "active");
    list.prepend(node);
  }

  function submitForm(event) {
    const form = event.target;
    if (!(form instanceof HTMLFormElement)) return;
    const path = new URL(form.action, window.location.href).pathname;
    if (!path.startsWith("/dashboard/")) return;

    event.preventDefault();
    const data = new FormData(form);

    if (path === "/dashboard/sandbox") {
      const name = String(data.get("name") || "Sandbox").trim();
      const sandboxId = String(data.get("csb_sandbox_id") || "").trim();
      addCard(name, sandboxId);
      closeModal(form);
      toast(`Sandbox “${name}” added to the fleet.`, "success");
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
          copyDatasetCopy = sandboxId;
          const label = copy.querySelector("span");
          if (label) label.textContent = sandboxId;
        }
      }
      closeModal(form);
      toast("Sandbox profile updated.", "success");
      return;
    }

    if (path.endsWith("/delete")) {
      const id = profileIdFromForm(form);
      const card = findCard(id);
      card?.remove();
      closeModal(form);
      toast("Sandbox profile deleted.", "success");
      return;
    }

    if (path.endsWith("/resume")) {
      const id = profileIdFromForm(form);
      const card = findCard(id);
      if (card) setStatus(card, "active");
      toast("Sandbox resumed.", "success");
      return;
    }

    if (path.endsWith("/hibernate")) {
      const id = profileIdFromForm(form);
      const card = findCard(id);
      if (card) setStatus(card, "sleeping");
      toast("Sandbox hibernated.", "success");
      return;
    }

    if (path.endsWith("/refresh")) {
      const id = profileIdFromForm(form);
      const card = findCard(id);
      if (card) toast("Status refreshed.", "info");
      return;
    }

    if (path.startsWith("/dashboard/files/")) {
      const card = event.target.closest(".article");
      card?.remove();
      toast("Artifact removed.", "success");
      return;
    }

    toast("Action completed.", "success");
  }

  function findCard(id) {
    return document.querySelector(`article[data-id="${id}"]`);
  }

  function updateCopyButton(element, sandboxId) {
    if (!element) return;
    element.dataset.copy = sandboxId || "";
    const label = element.querySelector("span");
    if (label) label.textContent = sandboxId || "";
  }

  document.addEventListener("submit", submitForm);

  document.addEventListener("click", (event) => {
    const link = event.target.closest?.('a[href^="/api/"], a[href^="http://testserver"]');
    if (!link) return;
    event.preventDefault();
    toast("The API is not part of the static preview. Run `make dev` locally.", "error");
  });

  document.addEventListener("DOMContentLoaded", () => {
    // Initialize copy buttons
    document.querySelectorAll(".copy-trigger").forEach((button) => {
      const card = button.closest(".article");
      if (!card) return;
      const id = card.dataset?.id;
      if (id) {
        const copy = button;
        const label = copy.querySelector("span");
        if (label) {
          // Fetch the sandbox ID from the card's hidden input or metadata
          const idInput = card.querySelector('input[name="csb_sandbox_id"]');
          const savedId = idInput ? idInput.value : "";
          copyDatasetCopy = savedId;
          if (label) label.textContent = savedId || "Sandbox";
        }
      }
    });
  });
})();

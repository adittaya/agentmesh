/* AgentMesh — dependency-free web app helpers. */

(function () {
  "use strict";

  const toastRoot = document.getElementById("toast-root");

  function showToast(message, type = "success", duration = 2600) {
    if (!toastRoot) return;
    const node = document.createElement("div");
    node.className = "toast";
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
      showToast("Copied to clipboard.", "success");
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

  document.addEventListener("submit", (event) => {
    const form = event.target;
    if (!(form instanceof HTMLFormElement)) return;
    const message = form.dataset.confirm;
    if (message && !window.confirm(message)) {
      event.preventDefault();
    }
  });

  // Menus close when you tap elsewhere or press Escape.
  const menus = document.querySelectorAll("[data-menu]");
  document.addEventListener("click", (event) => {
    menus.forEach((menu) => {
      if (menu.open && !menu.contains(event.target)) menu.open = false;
    });
  });
  document.addEventListener("keydown", (event) => {
    if (event.key === "Escape") menus.forEach((menu) => { menu.open = false; });
  });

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

  document.querySelectorAll("[data-poll-url]").forEach((node) => {
    const url = node.dataset.pollUrl;
    const interval = Number(node.dataset.pollInterval || 5000);
    if (!url || interval < 1000) return;
    let busy = false;

    const tick = async () => {
      if (document.hidden || busy) return;
      busy = true;
      try {
        const response = await fetch(url, {
          headers: { "X-Requested-With": "fetch" },
          credentials: "same-origin",
        });
        if (response.ok) {
          node.innerHTML = await response.text();
        }
      } catch (error) {
        console.error(error);
      } finally {
        busy = false;
      }
    };

    window.setInterval(tick, interval);
  });
})();

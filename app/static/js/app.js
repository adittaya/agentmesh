/* Sandbox Commander — small, dependency-free UI helpers. */

(function () {
  "use strict";

  function escapeHtml(value) {
    return String(value)
      .replaceAll("&", "&amp;")
      .replaceAll("<", "&lt;")
      .replaceAll(">", "&gt;")
      .replaceAll('"', "&quot;")
      .replaceAll("'", "&#039;");
  }

  function toast(message, type = "success", duration = 2800) {
    const root = document.getElementById("toast-root");
    if (!root) return;
    const node = document.createElement("div");
    node.className = "toast-item";
    node.dataset.type = type;
    node.setAttribute("role", "status");
    node.innerHTML =
      '<span class="mr-1.5">' +
      (type === "error" ? "✕" : type === "info" ? "ℹ" : "✓") +
      "</span>" +
      escapeHtml(message);
    root.appendChild(node);
    window.setTimeout(() => {
      node.style.opacity = "0";
      node.style.transform = "translateY(6px)";
      node.style.transition = "opacity .2s ease, transform .2s ease";
      window.setTimeout(() => node.remove(), 220);
    }, duration);
  }

  async function copyText(text, trigger) {
    if (!text) {
      toast("Nothing to copy.", "error");
      return false;
    }
    try {
      if (navigator.clipboard && window.isSecureContext) {
        await navigator.clipboard.writeText(text);
      } else {
        const textarea = document.createElement("textarea");
        textarea.value = text;
        textarea.setAttribute("readonly", "");
        textarea.style.position = "fixed";
        textarea.style.top = "-1000px";
        textarea.style.left = "-1000px";
        textarea.style.opacity = "0";
        document.body.appendChild(textarea);
        textarea.select();
        const ok = document.execCommand("copy");
        textarea.remove();
        if (!ok) throw new Error("execCommand failed");
      }
      if (trigger) {
        trigger.classList.add("copy-flash", "is-copied");
        window.setTimeout(() => {
          trigger.classList.remove("copy-flash", "is-copied");
        }, 900);
      }
      toast("Copied to clipboard.", "success");
      return true;
    } catch (error) {
      console.error(error);
      toast("Clipboard unavailable. Select and copy manually.", "error");
      return false;
    }
  }

  async function copyFromElement(id, trigger) {
    const element = document.getElementById(id);
    if (!element) return;
    await copyText(element.innerText || element.textContent || "", trigger);
  }

  async function copyAgentPrompt(trigger) {
    const prompt = window.SC_AGENT_PROMPT;
    if (!prompt) {
      toast("Agent prompt is not available on this page.", "error");
      return false;
    }
    const ok = await copyText(prompt, trigger);
    if (ok) {
      const includesToken =
        trigger?.dataset?.includesToken === "true" || prompt.includes("Authorization: Bearer ");
      toast(
        includesToken
          ? "Prompt copied — it includes your control-plane token."
          : "Prompt copied.",
        includesToken ? "info" : "success",
        4200,
      );
    }
    return ok;
  }

  function bindAutoDismiss() {
    document.querySelectorAll("[data-flash]").forEach((node) => {
      window.setTimeout(() => {
        node.classList.add("is-leaving");
        window.setTimeout(() => node.remove(), 260);
      }, 6500);
    });
  }

  document.addEventListener("DOMContentLoaded", () => {
    bindAutoDismiss();

    const mobileNav = document.getElementById("mobile-nav");
    const mobileToggle = document.getElementById("mobile-nav-toggle");
    mobileToggle?.addEventListener("click", () => {
      window.setTimeout(() => {
        mobileToggle.setAttribute(
          "aria-expanded",
          mobileNav && !mobileNav.classList.contains("hidden") ? "true" : "false",
        );
      }, 0);
    });

    document.querySelectorAll("#mobile-nav a").forEach((link) => {
      link.addEventListener("click", () => {
        mobileNav?.classList.add("hidden");
        mobileToggle?.setAttribute("aria-expanded", "false");
      });
    });
  });

  document.body?.addEventListener("htmx:responseError", () => {
    toast("Live update failed. Retrying on the next interval.", "error", 4200);
  });

  window.scToast = toast;
  window.scCopyText = copyText;
  window.scCopy = function (text, trigger) {
    void copyText(text, trigger);
  };
  window.scCopyFromId = copyFromElement;
  window.copyAgentPrompt = copyAgentPrompt;
})();

/* AgentMesh — dependency-free web app helpers. */

(function () {
  "use strict";

  const toastRoot = document.getElementById("toast-root");

  const reducedMotionQuery = window.matchMedia("(prefers-reduced-motion: reduce)");

  function reduceMotion() {
    return reducedMotionQuery.matches;
  }

  // One-shot material entrance for transient surfaces (dialogs and toasts).
  function animateEntrance(node, duration) {
    if (reduceMotion() || typeof node.animate !== "function") return;
    node.animate(
      [
        { opacity: 0, transform: "scale(0.96) translateY(6px)" },
        { opacity: 1, transform: "none" },
      ],
      { duration: duration, easing: "cubic-bezier(0.32, 0.72, 0, 1)" }
    );
  }

  // The top bar's glass gains a deeper scroll edge once content moves beneath it.
  const topbar = document.querySelector(".topbar");
  function syncScrollEdge() {
    if (topbar) topbar.classList.toggle("is-scrolled", window.scrollY > 4);
  }
  window.addEventListener("scroll", syncScrollEdge, { passive: true });
  syncScrollEdge();

  // Start with the white workspace. Dark mode is an explicit user choice.
  const themeButtons = document.querySelectorAll("[data-theme-toggle]");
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
    return document.documentElement.dataset.theme === "dark";
  }

  function syncThemeButtons() {
    const dark = isDarkTheme();
    const themeColor = document.querySelector('meta[name="theme-color"]');
    if (themeColor) themeColor.content = dark ? "#242B27" : "#F4F5F2";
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
  syncThemeButtons();

  function showToast(message, type = "success", duration = 3000) {
    if (!toastRoot) return;
    const node = document.createElement("div");
    node.className = "toast toast-" + type;
    node.dataset.type = type;
    node.setAttribute("role", type === "error" ? "alert" : "status");
    const label = document.createElement("span");
    label.textContent = message;
    const close = document.createElement("button");
    close.type = "button";
    close.className = "toast-close";
    close.setAttribute("aria-label", "Dismiss notification");
    close.textContent = "×";
    close.addEventListener("click", () => node.remove());
    node.append(label, close);
    toastRoot.appendChild(node);
    animateEntrance(node, 260);
    window.setTimeout(() => {
      node.classList.add("is-leaving");
      window.setTimeout(() => node.remove(), 220);
    }, duration);
  }

  // Raised by inline field validation so callers can show a focused message.
  class FieldValidationError extends Error {}

  const FETCH_TIMEOUT_MS = 30000;
  const TOAST_STORAGE_KEY = "agentmesh-pending-toast";
  let skipSwitchFlash = false;

  function queueToast(message, type) {
    try {
      window.sessionStorage.setItem(TOAST_STORAGE_KEY, JSON.stringify({ message, type }));
    } catch (error) {
      console.warn("Could not persist toast:", error);
    }
  }

  function drainQueuedToast() {
    try {
      const raw = window.sessionStorage.getItem(TOAST_STORAGE_KEY);
      if (!raw) return;
      window.sessionStorage.removeItem(TOAST_STORAGE_KEY);
      const pending = JSON.parse(raw);
      if (!pending || !pending.message) return;
      skipSwitchFlash = /project switched/i.test(pending.message);
      showToast(pending.message, pending.type || "success");
    } catch (error) {
      console.warn("Could not restore toast:", error);
    }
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
    // A copy-source selector keeps secrets in one DOM node instead of
    // duplicating them into a data attribute.
    const source = target.dataset.copySource;
    const field = source ? document.querySelector(source) : null;
    const text = field
      ? String(field.value ?? field.textContent ?? "")
      : target.dataset.copy || "";
    copyText(text, target);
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

  // API token visibility toggle for sandbox forms. The token is never stored
  // in browser storage or the DOM after submission — the server re-renders
  // the form without it.
  document.addEventListener("click", (event) => {
    const toggle = event.target.closest("[data-token-toggle]");
    if (!toggle) return;
    const wrap = toggle.closest(".input-with-action") || toggle.parentElement;
    const input = wrap && wrap.querySelector('input[type="password"], input[type="text"]');
    if (!input) return;
    const showing = input.type === "password";
    input.type = showing ? "text" : "password";
    toggle.setAttribute("aria-pressed", showing ? "true" : "false");
    toggle.setAttribute("aria-label", showing ? "Hide API token" : "Show API token");
    const text = toggle.querySelector(".token-toggle-label");
    if (text) text.textContent = showing ? "Hide" : "Show";
    const on = toggle.querySelector("[data-toggle-on]");
    const off = toggle.querySelector("[data-toggle-off]");
    if (on) on.hidden = showing;
    if (off) off.hidden = !showing;
    input.focus();
  });

  // OAuth start buttons keep their native form submission but show immediate
  // feedback while the browser navigates to Google.
  document.addEventListener("click", (event) => {
    const button = event.target.closest("[data-oauth-start]");
    if (!button || button.disabled) return;
    const label = button.querySelector("[data-oauth-label]");
    if (label) label.textContent = "Opening Google…";
  });

  // Progressive enhancement for the server-rendered "Add sandbox profile"
  // form: inline validation, required-field gating and a clear loading state.
  // The form still posts normally without JavaScript, so the backend contract
  // (CSRF token, field names, redirect and flash feedback) is unchanged.
  (function initSandboxForms() {
    const forms = document.querySelectorAll("[data-sandbox-form]");
    if (!forms.length) return;

    const requiredFields = (form) =>
      Array.from(form.querySelectorAll("[data-sandbox-required]"));
    const isFilled = (field) => String(field.value || "").trim().length > 0;

    function requiredMessage(field) {
      if (field.tagName === "SELECT") return "Choose a machine size.";
      if (field.name === "csb_api_key") return "Enter a CodeSandbox API token.";
      if (field.name === "name") return "Give this profile a name.";
      return "This field is required.";
    }

    // Local variant of markFieldError that does not steal focus on blur.
    function setFieldError(field, message) {
      const wrapper = field.closest(".field") || field.parentElement;
      if (!wrapper) return;
      let node = wrapper.querySelector(".field-error");
      if (!node) {
        node = document.createElement("div");
        node.className = "field-error";
        node.setAttribute("role", "alert");
        wrapper.appendChild(node);
      }
      node.textContent = message;
      field.setAttribute("aria-invalid", "true");
    }

    function clearFieldError(field) {
      const wrapper = field.closest(".field") || field.parentElement;
      const node = wrapper && wrapper.querySelector(".field-error");
      if (node) node.remove();
      field.removeAttribute("aria-invalid");
    }

    function validateField(field, reveal) {
      if (isFilled(field)) {
        clearFieldError(field);
        return true;
      }
      if (reveal) setFieldError(field, requiredMessage(field));
      return false;
    }

    function refreshSubmit(form) {
      const button = form.querySelector("[data-sandbox-submit]");
      if (!button || button.getAttribute("aria-busy") === "true") return;
      const complete = requiredFields(form).every(isFilled);
      button.disabled = !complete;
      button.setAttribute("aria-disabled", complete ? "false" : "true");
    }

    forms.forEach((form) => {
      const feedback = form.querySelector("[data-sandbox-feedback]");
      const button = form.querySelector("[data-sandbox-submit]");
      const label = form.querySelector("[data-submit-label]");

      function setFeedback(message, kind) {
        if (!feedback) return;
        feedback.textContent = message || "";
        if (kind) feedback.dataset.kind = kind;
        else delete feedback.dataset.kind;
      }

      refreshSubmit(form);
      // Autofill can populate fields without firing input/change events.
      window.setTimeout(() => refreshSubmit(form), 600);

      form.addEventListener("input", (event) => {
        const field = event.target;
        if (!(field instanceof HTMLElement) || !field.matches("[data-sandbox-required]")) return;
        validateField(field, field.getAttribute("aria-invalid") === "true");
        refreshSubmit(form);
        if (feedback && feedback.textContent) setFeedback("");
      });

      form.addEventListener("change", (event) => {
        const field = event.target;
        if (field instanceof HTMLElement && field.matches("[data-sandbox-required]")) {
          validateField(field, true);
        }
        refreshSubmit(form);
      });

      form.addEventListener("focusout", (event) => {
        const field = event.target;
        if (!(field instanceof HTMLElement) || !field.matches("[data-sandbox-required]")) return;
        validateField(field, true);
      });

      form.addEventListener("submit", (event) => {
        clearFieldErrors(form);
        const invalid = requiredFields(form).filter((field) => !validateField(field, true));
        if (invalid.length) {
          event.preventDefault();
          setFeedback("Fix the highlighted fields and try again.", "error");
          if (typeof invalid[0].focus === "function") invalid[0].focus();
          refreshSubmit(form);
          return;
        }
        if (!button) return;
        button.disabled = true;
        button.setAttribute("aria-busy", "true");
        button.classList.add("is-loading");
        if (label) label.textContent = "Creating profile…";
        setFeedback("Creating your sandbox profile…", "success");
      });
    });
  })();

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
      const summary = String(message || "").trim();
      heading.textContent = summary && summary.length <= 64 ? summary : "Confirm action";
      const body = document.createElement("p");
      body.textContent = heading.textContent === summary ? "Please review before continuing." : summary;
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
      animateEntrance(dialog, 280);
      document.body.style.overflow = "hidden";

      // Hide the rest of the app from assistive tech and keyboard users.
      const inertTargets = ["#main", ".topbar", ".bottom-nav"]
        .map((selector) => document.querySelector(selector))
        .filter(Boolean);
      const previousInert = inertTargets.map((node) => node.hasAttribute("inert"));
      inertTargets.forEach((node) => node.setAttribute("inert", ""));

      const focusable = () => Array.from(
        dialog.querySelectorAll("a[href], button:not([disabled]), input:not([disabled]), select:not([disabled]), textarea:not([disabled]), [tabindex]:not([tabindex='-1'])")
      );

      let settled = false;
      const finish = (value) => {
        if (settled) return;
        settled = true;
        document.removeEventListener("keydown", onKey);
        inertTargets.forEach((node, index) => {
          if (previousInert[index]) node.setAttribute("inert", "");
          else node.removeAttribute("inert");
        });
        backdrop.remove();
        document.body.style.overflow = "";
        resolve(value);
      };
      const onKey = (event) => {
        if (event.key === "Escape") {
          event.preventDefault();
          finish(false);
          return;
        }
        if (event.key === "Enter" && document.activeElement === accept) {
          event.preventDefault();
          finish(true);
          return;
        }
        if (event.key !== "Tab") return;
        const items = focusable();
        if (!items.length) return;
        const first = items[0];
        const last = items[items.length - 1];
        if (!dialog.contains(document.activeElement)) {
          event.preventDefault();
          first.focus();
        } else if (event.shiftKey && document.activeElement === first) {
          event.preventDefault();
          last.focus();
        } else if (!event.shiftKey && document.activeElement === last) {
          event.preventDefault();
          first.focus();
        }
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

  function closeProjectMenu(restoreFocus) {
    const selector = document.querySelector("[data-project-selector]");
    if (!selector) return;
    const menu = selector.querySelector("[data-project-menu]");
    const button = selector.querySelector("[data-project-toggle]");
    if (menu) menu.hidden = true;
    if (button) {
      button.setAttribute("aria-expanded", "false");
      if (restoreFocus) button.focus();
    }
    document.body.classList.remove("project-menu-open");
  }

  document.addEventListener("click", (event) => {
    const closeControl = event.target.closest("[data-menu-close]");
    if (closeControl) {
      const owner = closeControl.closest("[data-menu]");
      if (owner) {
        owner.open = false;
        // The full-screen sheet restores focus in its toggle handler, after
        // the background's inert state has been cleared.
        if (!owner.classList.contains("more-sheet")) {
          const summary = owner.querySelector("summary");
          if (summary) summary.focus();
        }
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
    if (selector && !selector.contains(event.target)) closeProjectMenu(false);
  });
  document.addEventListener("keydown", (event) => {
    if (event.key !== "Escape") return;
    menus.forEach((menu) => { menu.open = false; });
    closeProjectMenu(true);
  });

  // The full-screen "More" sheet is a modal: lock the page behind it, keep
  // keyboard focus inside the dialog, and return focus to the trigger on close.
  const SHEET_INERT_SELECTORS = [".topbar", "main.page", "footer", ".bottom-nav"];
  const SHEET_FOCUSABLE = "a[href], button:not([disabled]), input:not([disabled]), " +
    "select:not([disabled]), textarea:not([disabled]), [tabindex]:not([tabindex='-1'])";
  let activeSheet = null;
  let sheetOverflow = "";
  let sheetInertTargets = [];
  let sheetInertState = [];
  let sheetNavClick = false;

  function sheetFocusable(panel) {
    return Array.from(panel.querySelectorAll(SHEET_FOCUSABLE))
      .filter((node) => !node.closest("[hidden]") && node.getAttribute("aria-hidden") !== "true");
  }

  function openSheetModal(sheet) {
    if (activeSheet === sheet) return;
    if (activeSheet) {
      // Only one sheet may own the scroll lock and inert bookkeeping.
      sheet.open = false;
      return;
    }
    const panel = sheet.querySelector(".more-panel");
    if (!panel) return;
    activeSheet = sheet;
    sheetNavClick = false;
    panel.setAttribute("aria-modal", "true");
    sheetOverflow = document.documentElement.style.overflow;
    document.documentElement.style.overflow = "hidden";
    sheetInertTargets = SHEET_INERT_SELECTORS
      .map((selector) => document.querySelector(selector))
      // A sheet nested in .bottom-nav must not inert its own panel.
      .filter((node) => node && !node.contains(sheet));
    sheetInertState = sheetInertTargets.map((node) => node.hasAttribute("inert"));
    sheetInertTargets.forEach((node) => node.setAttribute("inert", ""));
    const entry = panel.querySelector(".sheet-close") || panel.querySelector(".more-nav-item");
    if (entry) entry.focus({ preventScroll: true });
  }

  function closeSheetModal(sheet) {
    if (activeSheet !== sheet) return;
    activeSheet = null;
    document.documentElement.style.overflow = sheetOverflow;
    sheetOverflow = "";
    sheetInertTargets.forEach((node, index) => {
      if (sheetInertState[index]) node.setAttribute("inert", "");
      else node.removeAttribute("inert");
    });
    sheetInertTargets = [];
    sheetInertState = [];
    const navigating = sheetNavClick;
    sheetNavClick = false;
    if (!navigating) {
      const summary = sheet.querySelector("summary");
      if (summary) summary.focus({ preventScroll: true });
    }
  }

  document.querySelectorAll(".more-sheet[data-menu]").forEach((sheet) => {
    sheet.addEventListener("toggle", () => {
      document.body.classList.toggle("sheet-open", sheet.open);
      if (sheet.open) openSheetModal(sheet);
      else closeSheetModal(sheet);
    });
  });

  // A nav link click means the page is about to change; leave focus alone.
  document.addEventListener("click", (event) => {
    if (!activeSheet) return;
    const link = event.target.closest(".more-panel .more-nav-item");
    if (!link || !activeSheet.contains(link)) return;
    sheetNavClick = true;
    // If navigation was cancelled and the sheet stays open, don't let this
    // leak into a later, unrelated close.
    window.setTimeout(() => { sheetNavClick = false; }, 1000);
  });

  document.addEventListener("keydown", (event) => {
    if (!activeSheet) return;
    if (event.key === "Escape") {
      // The menu handler above closes the sheet; Escape is not link navigation.
      sheetNavClick = false;
      return;
    }
    if (!activeSheet.open || event.key !== "Tab") return;
    const panel = activeSheet.querySelector(".more-panel");
    if (!panel) return;
    const items = sheetFocusable(panel);
    if (!items.length) return;
    const first = items[0];
    const last = items[items.length - 1];
    if (!panel.contains(document.activeElement)) {
      event.preventDefault();
      first.focus();
    } else if (event.shiftKey && document.activeElement === first) {
      event.preventDefault();
      last.focus();
    } else if (!event.shiftKey && document.activeElement === last) {
      event.preventDefault();
      first.focus();
    }
  });

  // Sheets track the pointer 1:1 and hand its velocity to the dismiss spring.
  function clamp(value, min, max) {
    return Math.min(max, Math.max(min, value));
  }

  function rubberband(overshoot, dimension, constant = 0.55) {
    return (overshoot * dimension * constant) / (dimension + constant * Math.abs(overshoot));
  }

  function projectRest(velocity) {
    return (velocity / 1000) * 0.998 / (1 - 0.998);
  }

  function translateYOf(node) {
    const transform = window.getComputedStyle(node).transform;
    const match = transform && /matrix(3d)?\(([^)]+)\)/.exec(transform);
    if (!match) return 0;
    const parts = match[2].split(",").map(Number);
    const index = match[1] ? 13 : 5;
    return Number.isFinite(parts[index]) ? parts[index] : 0;
  }

  function pointerVelocity(samples, now) {
    const recent = samples.filter((sample) => now - sample.t <= 120);
    const points = recent.length > 1 ? recent : samples.slice(-2);
    if (points.length < 2) return 0;
    const first = points[0];
    const last = points[points.length - 1];
    const elapsed = last.t - first.t;
    if (elapsed <= 0) return 0;
    return ((last.y - first.y) / elapsed) * 1000;
  }

  document.querySelectorAll(".more-sheet .sheet-handle").forEach((handle) => {
    const sheet = handle.closest(".more-sheet");
    const panel = handle.closest(".more-panel");
    if (!sheet || !panel) return;
    let drag = null;
    let flight = null;

    function stopTracking() {
      if (!drag) return;
      const id = drag.id;
      drag = null;
      handle.removeEventListener("pointermove", onMove);
      handle.removeEventListener("pointerup", onEnd);
      handle.removeEventListener("pointercancel", onEnd);
      handle.removeEventListener("lostpointercapture", onEnd);
      if (handle.hasPointerCapture && handle.hasPointerCapture(id)) {
        handle.releasePointerCapture(id);
      }
    }

    function finish(close) {
      if (flight) {
        flight.cancel();
        flight = null;
      }
      panel.style.transition = "";
      panel.style.transform = "";
      if (close && sheet.open) {
        sheet.open = false;
        const summary = sheet.querySelector("summary");
        if (summary) summary.focus();
      }
    }

    function settle(from, velocity) {
      const height = panel.getBoundingClientRect().height ||
        sheet.getBoundingClientRect().height || window.innerHeight;
      const close = from + projectRest(velocity) > height * 0.45 || velocity > 500;
      const to = close ? height : 0;
      const duration = clamp(
        (Math.abs(from - to) / Math.max(Math.abs(velocity), 600)) * 1000,
        160,
        420
      );
      panel.style.transform = "translateY(" + from + "px)";
      if (typeof panel.animate !== "function") {
        panel.style.transform = "translateY(" + to + "px)";
        finish(close);
        return;
      }
      const anim = panel.animate(
        [
          { transform: "translateY(" + from + "px)" },
          { transform: "translateY(" + to + "px)" },
        ],
        { duration: duration, easing: "cubic-bezier(0.32, 0.72, 0, 1)" }
      );
      flight = anim;
      anim.onfinish = () => {
        if (flight === anim) flight = null;
        finish(close);
      };
      anim.oncancel = () => { if (flight === anim) flight = null; };
    }

    function onMove(event) {
      if (!drag || event.pointerId !== drag.id) return;
      const samples = drag.samples;
      samples.push({ y: event.clientY, t: event.timeStamp });
      if (samples.length > 6) samples.shift();
      let delta = event.clientY - drag.startY;
      if (!drag.engaged) {
        if (Math.abs(delta) < 10) return;
        drag.engaged = true;
        // Absorb the threshold so tracking begins without a visible jump.
        drag.startY = event.clientY - Math.sign(delta) * 10;
        delta = event.clientY - drag.startY;
      }
      let y = drag.baseY + delta;
      if (y < 0) {
        const dimension = panel.getBoundingClientRect().height || window.innerHeight;
        y = -rubberband(-y, dimension);
      }
      drag.y = y;
      panel.style.transform = "translateY(" + y + "px)";
    }

    function onEnd(event) {
      if (!drag || event.pointerId !== drag.id) return;
      const gesture = drag;
      const interrupted = event.type === "pointercancel" || event.type === "lostpointercapture";
      stopTracking();
      if (interrupted || !gesture.engaged) {
        settle(translateYOf(panel), 0);
        return;
      }
      settle(translateYOf(panel), pointerVelocity(gesture.samples, event.timeStamp));
    }

    function onDown(event) {
      if (reduceMotion() || drag || !sheet.open) return;
      if (event.pointerType === "mouse" && event.button !== 0) return;
      // Re-grabbing mid-flight resumes from the current on-screen position.
      const from = translateYOf(panel);
      if (flight) {
        flight.cancel();
        flight = null;
      }
      panel.style.transition = "none";
      panel.style.transform = "translateY(" + from + "px)";
      drag = {
        id: event.pointerId,
        startY: event.clientY,
        baseY: from,
        y: from,
        engaged: false,
        samples: [{ y: event.clientY, t: event.timeStamp }],
      };
      if (handle.setPointerCapture) handle.setPointerCapture(event.pointerId);
      handle.addEventListener("pointermove", onMove);
      handle.addEventListener("pointerup", onEnd);
      handle.addEventListener("pointercancel", onEnd);
      handle.addEventListener("lostpointercapture", onEnd);
    }

    handle.addEventListener("pointerdown", onDown);
    sheet.addEventListener("toggle", () => {
      if (sheet.open) return;
      // Escape and outside clicks can close the sheet mid-gesture.
      stopTracking();
      if (flight) {
        flight.cancel();
        flight = null;
      }
      panel.style.transition = "";
      panel.style.transform = "";
    });
  });

  // Project selector: switch the active workspace, keeping the user's page.
  const projectToggle = document.querySelector("[data-project-toggle]");
  if (projectToggle) {
    projectToggle.addEventListener("click", () => {
      const menu = document.querySelector("[data-project-menu]");
      if (!menu) return;
      menu.hidden = !menu.hidden;
      projectToggle.setAttribute("aria-expanded", menu.hidden ? "false" : "true");
      document.body.classList.toggle("project-menu-open", !menu.hidden);
      if (!menu.hidden) {
        const current = menu.querySelector('[aria-selected="true"]') ||
          menu.querySelector("button.project-option") || menu.querySelector(".project-option");
        if (current) current.focus();
      }
    });
  }

  // Project options are real POST forms so they work without JavaScript too.
  document.addEventListener("submit", async (event) => {
    const form = event.target;
    if (!(form instanceof HTMLFormElement) || !form.matches("[data-project-switch]")) return;
    event.preventDefault();
    const button = form.querySelector('button[type="submit"]');
    if (button) button.disabled = true;
    form.setAttribute("aria-busy", "true");
    const field = form.elements.namedItem("csrf_token");
    const token = (field && field.value) || csrfToken();
    const name = form.dataset.projectName ||
      (button && button.querySelector("span") ? button.querySelector("span").textContent.trim() : "") ||
      "project";
    try {
      const response = await fetch(form.action, {
        method: "POST",
        credentials: "same-origin",
        headers: { "Content-Type": "application/x-www-form-urlencoded" },
        body: new URLSearchParams({ csrf_token: token }),
      });
      if (!response.ok && response.status !== 303) throw new Error("Project switch failed");
      closeProjectMenu(false);
      queueToast("Switched to " + name, "success");
      showToast("Switched to " + name, "success");
      // The fetch already consumed the flash; keep the current path (including
      // any /{project_id}/ prefix) and never re-add ?switched=1.
      const next = new URL(window.location.href);
      const segments = next.pathname.split("/").filter(Boolean);
      if (segments[0] === "projects" && segments[2] === "select") next.pathname = "/projects";
      next.searchParams.delete("switched");
      window.location.assign(next.toString());
    } catch (error) {
      console.error(error);
      showToast("Could not switch project. Try again.", "error");
    } finally {
      form.removeAttribute("aria-busy");
      if (button) button.disabled = false;
    }
  });

  // Backwards compatibility for callers that still use data-project-option.
  document.addEventListener("click", async (event) => {
    const option = event.target.closest("[data-project-option]");
    if (!option || option.closest("[data-project-switch]")) return;
    event.preventDefault();
    const url = option.dataset.projectOption;
    if (!url) return;
    try {
      const response = await fetch(url, {
        method: "POST",
        credentials: "same-origin",
        headers: { "Content-Type": "application/x-www-form-urlencoded" },
        body: new URLSearchParams({ csrf_token: csrfToken() }),
      });
      if (!response.ok && response.status !== 303) throw new Error("Project switch failed");
      closeProjectMenu(false);
      const label = "Switched to " + (option.textContent.trim() || "project");
      queueToast(label, "success");
      showToast(label, "success");
      const next = new URL(window.location.href);
      const segments = next.pathname.split("/").filter(Boolean);
      if (segments[0] === "projects" && segments[2] === "select") next.pathname = "/projects";
      next.searchParams.delete("switched");
      window.location.assign(next.toString());
    } catch (error) {
      console.error(error);
      showToast("Could not switch project. Try again.", "error");
    }
  });

  document.querySelectorAll("[data-project-menu] .project-option").forEach((option) => {
    option.setAttribute("role", "option");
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

  // One toast system: fold server-rendered flashes into showToast.
  drainQueuedToast();
  document.querySelectorAll(".toast-stack, .auth-alerts").forEach((stack) => {
    stack.querySelectorAll("[data-flash], .auth-alert").forEach((flash) => {
      const message = flash.textContent.trim();
      if (skipSwitchFlash && /project switched/i.test(message)) return;
      const match = /(?:^|\s)(?:flash|auth-alert)-(\w+)/.exec(flash.className);
      const category = flash.dataset.category || (match ? match[1] : "info");
      const type = category === "error" ? "error" : category === "warning" ? "warning" : "success";
      showToast(message, type);
    });
    stack.remove();
  });

  // ── Search & filter ──────────────────────────────────────────────────────
  function applyFilters(scope) {
    const search = scope.querySelector("[data-search]");
    const term = search ? search.value.trim().toLowerCase() : "";
    const activeFilters = Array.from(scope.querySelectorAll('[data-filter][aria-pressed="true"]'))
      .map((button) => button.dataset.filter)
      .filter((value) => value !== "all");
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
    const scope = chip.closest("[data-search-scope]") || document;
    if (chip.dataset.filter === "all") {
      // "All" is mutually exclusive with the other chips.
      scope.querySelectorAll("[data-filter]").forEach((button) => {
        button.setAttribute("aria-pressed", button === chip ? "true" : "false");
      });
    } else {
      chip.setAttribute(
        "aria-pressed",
        chip.getAttribute("aria-pressed") === "true" ? "false" : "true",
      );
      const allChip = scope.querySelector('[data-filter="all"]');
      if (allChip) allChip.setAttribute("aria-pressed", "false");
    }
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

  function startProgress(button, container) {
    if (button) button.setAttribute("aria-busy", "true");
    if (!container) return null;
    const node = document.createElement("div");
    node.className = "action-progress";
    node.setAttribute("role", "status");
    node.textContent = "Working… 0s";
    container.appendChild(node);
    const started = Date.now();
    const timer = window.setInterval(() => {
      node.textContent = "Working… " + Math.floor((Date.now() - started) / 1000) + "s";
    }, 1000);
    return { node, timer };
  }

  function stopProgress(button, progress) {
    if (progress) {
      window.clearInterval(progress.timer);
      progress.node.remove();
    }
    if (button) button.removeAttribute("aria-busy");
  }

  function scrollResultIntoView(container) {
    if (container && window.innerWidth < 700 && typeof container.scrollIntoView === "function") {
      container.scrollIntoView({ block: "nearest" });
    }
  }

  function withFetchTimeout(controller, onTimeout) {
    const timer = window.setTimeout(() => {
      onTimeout();
      controller.abort();
    }, FETCH_TIMEOUT_MS);
    return () => window.clearTimeout(timer);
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
      else if (index === current) step.dataset.state = "current";
      else step.dataset.state = "todo";
    });
  }

  async function runAsyncForm(form) {
    const target = document.querySelector(form.dataset.asyncTarget || "[data-action-result]");
    const button = form.querySelector('[type="submit"]');
    if (button) button.disabled = true;
    showLoading(target);
    const progress = startProgress(button, target);
    const url = form.action || window.location.href;
    const controller = new AbortController();
    let timedOut = false;
    const clearTimeoutTimer = withFetchTimeout(controller, () => { timedOut = true; });
    try {
      const response = await fetch(url, {
        method: "POST",
        credentials: "same-origin",
        headers: {
          "Content-Type": "application/json",
          "X-CSRF-Token": csrfToken(),
        },
        body: JSON.stringify(collectForm(form)),
        signal: controller.signal,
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
        scrollResultIntoView(target);
      }
      return data;
    } catch (error) {
      if (error instanceof FieldValidationError) {
        showToast(error.message, "error");
        return undefined;
      }
      console.error(error);
      const message = timedOut || error.name === "AbortError"
        ? "The request timed out after 30 seconds. Try again."
        : "Could not reach AgentMesh. Check your connection.";
      showToast(message, "error");
      if (target) renderOutput(target, { error: { message } });
      return undefined;
    } finally {
      clearTimeoutTimer();
      stopProgress(button, progress);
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

  function clearFieldErrors(form) {
    form.querySelectorAll(".field-error").forEach((node) => node.remove());
    form.querySelectorAll('[aria-invalid="true"]').forEach((field) => field.removeAttribute("aria-invalid"));
  }

  function markFieldError(field, message) {
    const wrapper = field.closest(".field") || field.parentElement;
    if (!wrapper) return;
    let node = wrapper.querySelector(".field-error");
    if (!node) {
      node = document.createElement("div");
      node.className = "field-error";
      node.setAttribute("role", "alert");
      wrapper.appendChild(node);
    }
    node.textContent = message;
    field.setAttribute("aria-invalid", "true");
    if (typeof field.focus === "function") field.focus({ preventScroll: true });
  }

  function fieldByName(form, name) {
    return Array.from(form.querySelectorAll("[name]")).find((field) => field.name === name) || null;
  }

  function invalidJsonError() {
    return new FieldValidationError("Fix the highlighted JSON field and try again.");
  }

  function collectForm(form) {
    clearFieldErrors(form);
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
              try { value = JSON.parse(value); }
              catch (error) {
                markFieldError(field, "Enter valid JSON for this field.");
                throw invalidJsonError();
              }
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
        catch (error) {
          const field = fieldByName(form, key);
          if (field) markFieldError(field, "Enter valid JSON for this field.");
          throw invalidJsonError();
        }
        return;
      }
      if (key.startsWith("json:")) {
        if (value === "") return;
        try { setPath(data, key.slice(5), JSON.parse(value)); }
        catch (error) {
          const field = fieldByName(form, key);
          if (field) markFieldError(field, "Enter valid JSON for this field.");
          throw invalidJsonError();
        }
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

  function humanizeStatus(value) {
    return String(value)
      .replace(/[_-]+/g, " ")
      .trim()
      .replace(/\b\w/g, (letter) => letter.toUpperCase());
  }

  // Template contract: a button inside [data-status-card] updates that card's
  // [data-status-label] whenever the response carries status/state/specs.
  function patchStatusCard(button, data) {
    if (!data || typeof data !== "object") return;
    if (!("status" in data) && !("state" in data) && !("specs" in data)) return;
    const card = button.closest("[data-status-card]");
    if (!card) return;
    const label = card.querySelector("[data-status-label]");
    if (!label) return;
    const raw = data.status ?? data.state ?? (data.specs && (data.specs.status ?? data.specs.state));
    if (raw === undefined || raw === null || raw === "") return;
    label.textContent = humanizeStatus(raw);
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
    const progress = startProgress(button, target);
    const controller = new AbortController();
    let timedOut = false;
    const clearTimeoutTimer = withFetchTimeout(controller, () => { timedOut = true; });
    try {
      const response = await fetch(url, {
        method: "POST",
        credentials: "same-origin",
        headers: { "Content-Type": "application/json", "X-CSRF-Token": csrfToken() },
        body: JSON.stringify(body),
        signal: controller.signal,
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
        patchStatusCard(button, data);
        showToast(button.dataset.success || "Operation completed.", "success");
        scrollResultIntoView(target);
      } else {
        showToast(data.detail || data.error?.message || "Operation failed.", "error");
      }
    } catch (error) {
      console.error(error);
      const message = timedOut || error.name === "AbortError"
        ? "The request timed out after 30 seconds. Try again."
        : "Could not reach AgentMesh.";
      showToast(message, "error");
      if (target) renderOutput(target, { error: { message } });
    } finally {
      clearTimeoutTimer();
      stopProgress(button, progress);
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
  const POLL_FOCUSABLE = "button, a[href], input, select, textarea, [tabindex]:not([tabindex='-1'])";

  function pollKey(node, index) {
    return node.id || node.dataset.taskId || node.dataset.pollKey || node.dataset.label || "index-" + index;
  }

  // Fetch into a detached fragment, then replace only children that changed.
  // Nodes are keyed by id/data-task-id (falling back to their position) so
  // expanding panels and keyboard focus survive a refresh.
  function reconcilePolledChildren(current, incoming) {
    const active = document.activeElement;
    const focused = active && current.contains(active) && active !== current ? active : null;
    const foundOwner = focused ? focused.closest("[data-task-id], [id]") : null;
    const owner = foundOwner && foundOwner !== current && current.contains(foundOwner) ? foundOwner : null;
    const focusKey = owner ? pollKey(owner, -1) : null;
    const focusables = Array.from((owner || current).querySelectorAll(POLL_FOCUSABLE));
    const focusIndex = focused ? focusables.indexOf(focused) : -1;

    const all = Array.from(current.children);
    const badges = all.filter((child) =>
      child.hasAttribute("data-poll-status") || child.hasAttribute("data-poll-error"));
    const original = all.filter((child) =>
      !child.hasAttribute("data-poll-status") && !child.hasAttribute("data-poll-error"));
    const fresh = Array.from(incoming.children);
    const byKey = new Map(original.map((child, index) => [pollKey(child, index), child]));
    const merged = fresh.map((child, index) => {
      const existing = byKey.get(pollKey(child, index));
      return existing && existing.outerHTML === child.outerHTML ? existing : child;
    });
    const changed = merged.length !== original.length ||
      merged.some((child, index) => child !== original[index]);
    if (!changed) return;

    current.replaceChildren(...badges, ...merged);

    if (focusKey || focusIndex >= 0) {
      const nextOwner = focusKey
        ? Array.from(current.querySelectorAll("[data-task-id], [id]"))
          .find((node) => pollKey(node, -1) === focusKey)
        : null;
      const scope = nextOwner || current;
      const candidates = Array.from(scope.querySelectorAll(POLL_FOCUSABLE));
      const target = (focusIndex >= 0 && candidates[focusIndex]) || candidates[0];
      if (target) target.focus({ preventScroll: true });
    }
  }

  document.querySelectorAll("[data-poll-url]").forEach((node) => {
    const url = node.dataset.pollUrl;
    const interval = Number(node.dataset.pollInterval || 5000);
    if (!url || interval < 1000) return;
    let busy = false;
    let failures = 0;
    let statusEl = null;
    let errorEl = null;

    function badge(attr, className, text) {
      let el = attr === "data-poll-status" ? statusEl : errorEl;
      if (!el || !el.isConnected || !el.parentElement) {
        el = document.createElement("div");
        el.className = className;
        el.setAttribute(attr, "");
        el.setAttribute("role", attr === "data-poll-error" ? "alert" : "status");
        node.parentElement.insertBefore(el, node);
        if (attr === "data-poll-status") statusEl = el;
        else errorEl = el;
      }
      if (text !== undefined) el.textContent = text;
      return el;
    }

    const tick = async () => {
      // Hidden tabs keep their current markup; retry on the next visible tick.
      if (document.hidden || busy || !document.body.contains(node)) {
        window.setTimeout(tick, interval);
        return;
      }
      busy = true;
      node.setAttribute("aria-busy", "true");
      let delay = interval;
      try {
        const response = await fetch(url, {
          headers: { "X-Requested-With": "fetch" },
          credentials: "same-origin",
        });
        if (!response.ok) throw new Error("Poll failed (" + response.status + ")");
        const holder = document.createElement("template");
        holder.innerHTML = await response.text();
        reconcilePolledChildren(node, holder.content);
        failures = 0;
        if (errorEl && errorEl.isConnected) {
          errorEl.remove();
          errorEl = null;
        }
        badge("data-poll-status", "poll-status", "Updated " + new Date().toLocaleTimeString());
      } catch (error) {
        console.error(error);
        failures += 1;
        const box = badge("data-poll-error", "error-state");
        box.replaceChildren(
          textNode("strong", "Live update paused"),
          textNode("span", "Reconnecting automatically. You can still use all controls.")
        );
        delay = failures >= 2 ? 30000 : 15000;
      } finally {
        busy = false;
        node.removeAttribute("aria-busy");
        window.setTimeout(tick, delay);
      }
    };

    window.setTimeout(tick, interval);
  });

  // Quick-jump command palette (Ctrl+K / Cmd+K or header search icon).
  const cmdPalette = document.querySelector("[data-cmd-palette]");
  if (cmdPalette) {
    const cmdInput = cmdPalette.querySelector("[data-cmd-input]");
    const cmdEmpty = cmdPalette.querySelector("[data-cmd-empty]");
    const cmdItems = Array.from(cmdPalette.querySelectorAll("[data-cmd-item]"));
    const cmdGroups = Array.from(cmdPalette.querySelectorAll(".cmd-group"));
    let lastFocus = null;
    let activeIdx = -1;

    const visibleItems = () => cmdItems.filter((el) => !el.hidden);

    const setActive = (idx) => {
      const vis = visibleItems();
      vis.forEach((el) => el.classList.remove("is-active"));
      if (!vis.length) {
        activeIdx = -1;
        return;
      }
      activeIdx = ((idx % vis.length) + vis.length) % vis.length;
      vis[activeIdx].classList.add("is-active");
      vis[activeIdx].scrollIntoView({ block: "nearest" });
    };

    const filterCmd = (query) => {
      const q = (query || "").trim().toLowerCase();
      let shown = 0;
      cmdItems.forEach((el) => {
        const hay = (el.textContent + " " + (el.dataset.keywords || "")).toLowerCase();
        const match = !q || hay.includes(q);
        el.hidden = !match;
        if (match) shown += 1;
      });
      cmdGroups.forEach((grp) => {
        let next = grp.nextElementSibling;
        let hasVisible = false;
        while (next && !next.classList.contains("cmd-group") && !next.hasAttribute("data-cmd-empty")) {
          if (next.matches("[data-cmd-item]") && !next.hidden) hasVisible = true;
          next = next.nextElementSibling;
        }
        grp.hidden = !hasVisible;
      });
      if (cmdEmpty) cmdEmpty.hidden = shown > 0;
      setActive(shown > 0 ? 0 : -1);
    };

    const openCmd = () => {
      lastFocus = document.activeElement;
      cmdPalette.hidden = false;
      document.body.classList.add("cmd-open");
      if (cmdInput) {
        cmdInput.value = "";
        filterCmd("");
        cmdInput.focus();
      }
    };

    const closeCmd = () => {
      cmdPalette.hidden = true;
      document.body.classList.remove("cmd-open");
      if (lastFocus && typeof lastFocus.focus === "function") lastFocus.focus();
    };

    document.querySelectorAll("[data-cmd-open]").forEach((btn) => {
      btn.addEventListener("click", openCmd);
    });
    cmdPalette.querySelectorAll("[data-cmd-close]").forEach((btn) => {
      btn.addEventListener("click", closeCmd);
    });
    cmdPalette.addEventListener("click", (event) => {
      if (event.target === cmdPalette) closeCmd();
    });
    if (cmdInput) {
      cmdInput.addEventListener("input", () => filterCmd(cmdInput.value));
      cmdInput.addEventListener("keydown", (event) => {
        if (event.key === "ArrowDown") {
          event.preventDefault();
          setActive(activeIdx + 1);
        } else if (event.key === "ArrowUp") {
          event.preventDefault();
          setActive(activeIdx - 1);
        } else if (event.key === "Enter") {
          const vis = visibleItems();
          if (activeIdx >= 0 && vis[activeIdx]) {
            event.preventDefault();
            vis[activeIdx].click();
          }
        }
      });
    }
    document.addEventListener("keydown", (event) => {
      if ((event.ctrlKey || event.metaKey) && event.key.toLowerCase() === "k") {
        event.preventDefault();
        if (cmdPalette.hidden) openCmd();
        else closeCmd();
      } else if (event.key === "Escape" && !cmdPalette.hidden) {
        event.preventDefault();
        closeCmd();
      }
    });
  }

  // Expose a small API for page-specific enhancement without inline scripts.
  window.AgentMesh = {
    toast: showToast,
    confirm: confirmAction,
    output: renderOutput,
    filters: applyFilters,
  };
})();

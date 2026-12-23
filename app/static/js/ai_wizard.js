/* AgentMesh — guided profile creation wizard (external for CSP). */
(function () {
  // Step 1: live preview of the profile id the name will produce (clash-aware,
  // so a duplicate name shows "main-gemini-2" rather than surprising later).
  var wzName = document.querySelector('[data-ai-wz-name]');
  var wzSlugPreview = document.querySelector('[data-ai-wz-slug-preview]');
  var wzSlugInput = document.querySelector('[data-ai-wz-slug]');
  var wzSlugTimer = null;
  function wzPreviewSlug() {
    if (!wzSlugPreview) return;
    var value = wzName ? wzName.value.trim() : '';
    if (!value) { wzSlugPreview.textContent = 'Profile id is generated from this name.'; return; }
    if (wzSlugTimer) clearTimeout(wzSlugTimer);
    wzSlugTimer = setTimeout(function () {
      fetch('/ai/profiles/suggest-slug?name=' + encodeURIComponent(value))
        .then(function (r) { return r.json(); })
        .then(function (data) {
          if (data && data.slug) {
            wzSlugPreview.textContent = 'Profile id will be: ' + data.slug;
            if (wzSlugInput && !wzSlugInput.value) wzSlugInput.placeholder = data.slug;
          }
        })
        .catch(function () { /* best-effort */ });
    }, 350);
  }
  if (wzName) wzName.addEventListener('input', wzPreviewSlug);
  wzPreviewSlug();

  // Step 2: reveal the custom-provider fields only when Custom is chosen.
  var providerSelect = document.querySelector('[data-ai-wz-provider]');
  var customFields = document.querySelector('[data-ai-wz-custom]');
  function syncCustom() {
    if (!providerSelect || !customFields) return;
    customFields.hidden = providerSelect.value !== '__custom__';
  }
  if (providerSelect) { providerSelect.addEventListener('change', syncCustom); syncCustom(); }

  // Step 2 (custom): derive the provider id from the display name and
  // auto-fill the connection settings from the base URL.
  var wzCName = document.querySelector('[data-ai-wz-cname]');
  var wzCBase = document.querySelector('[data-ai-wz-cbase]');
  var wzCIdPreview = document.querySelector('[data-ai-wz-cid-preview]');
  var wzCDetected = document.querySelector('[data-ai-wz-cdetected]');
  var wzCAdvanced = document.querySelector('[data-ai-wz-cadvanced]');
  var wzCAdapter = document.querySelector('[data-ai-wz-cadapter]');
  var wzCPath = document.querySelector('[data-ai-wz-cpath]');
  var wzCAuth = document.querySelector('[data-ai-wz-cauth]');
  var wzCScheme = document.querySelector('[data-ai-wz-cscheme]');
  var wzCOps = document.querySelector('[data-ai-wz-cops]');

  function wzSlug(value) {
    return String(value || '').toLowerCase().replace(/[^a-z0-9]+/g, '-').replace(/^-+|-+$/g, '').slice(0, 40);
  }
  function wzSyncId() {
    if (!wzCIdPreview || !wzCName) return;
    var fromName = wzSlug(wzCName.value);
    wzCIdPreview.textContent = fromName ? 'Provider id will be: ' + fromName : 'The provider id is generated from this name.';
  }
  if (wzCName) wzCName.addEventListener('input', wzSyncId);
  wzSyncId();

  var wzInferTimer = null;
  function wzInfer() {
    if (!wzCBase) return;
    var base = wzCBase.value.trim();
    if (!base) return;
    if (wzInferTimer) clearTimeout(wzInferTimer);
    wzInferTimer = setTimeout(function () {
      var url = '/ai/providers/infer-config?base_url=' + encodeURIComponent(base) +
        '&name=' + encodeURIComponent(wzCName ? wzCName.value : '');
      fetch(url).then(function (r) { return r.json(); }).then(function (cfg) {
        if (!cfg || typeof cfg !== 'object') return;
        if (wzCAdapter && cfg.adapter) {
          var has = Array.prototype.some.call(wzCAdapter.options, function (o) { return o.value === cfg.adapter; });
          if (has) wzCAdapter.value = cfg.adapter;
        }
        if (wzCPath && cfg.models_path) wzCPath.value = cfg.models_path;
        if (wzCAuth && cfg.auth_header) wzCAuth.value = cfg.auth_header;
        if (wzCScheme) wzCScheme.value = cfg.auth_scheme || '';
        if (wzCOps && cfg.operations && cfg.operations.length) wzCOps.value = cfg.operations.join(', ');
        if (wzCDetected) {
          var label = cfg.adapter === 'gemini' ? 'Gemini' : (cfg.adapter === 'anthropic' ? 'Anthropic' : 'OpenAI-compatible');
          wzCDetected.textContent = cfg.known
            ? 'Detected ' + label + ' · scans ' + (cfg.models_path || '/models')
            : (cfg.message || 'Review the connection settings below.');
        }
        if (wzCAdvanced && cfg.known === false) wzCAdvanced.open = true;
      }).catch(function () { /* best-effort */ });
    }, 350);
  }
  if (wzCBase) { wzCBase.addEventListener('input', wzInfer); wzCBase.addEventListener('blur', wzInfer); }

  // Step 4: picking a model enables the Next button. The full configuration
  // (use case, variant, context) is reviewed and edited on step 5.
  // Progressive enhancement: the button is enabled in HTML so the step still
  // works if scripts are blocked; JS disables it until a model is picked.
  var modelIdInput = document.getElementById('ai-wz-model-id');
  var nextBtn = document.getElementById('ai-wz-next');
  function syncModel(label) {
    if (modelIdInput) modelIdInput.value = label.dataset.modelId || '';
    if (nextBtn) nextBtn.disabled = false;
    document.querySelectorAll('[data-ai-wz-model]').forEach(function (item) {
      item.classList.toggle('is-selected', item === label);
    });
  }
  var hasSelected = false;
  document.querySelectorAll('[data-ai-wz-model]').forEach(function (label) {
    label.addEventListener('click', function () { syncModel(label); });
    var radio = label.querySelector('input[type="radio"]');
    if (radio) radio.addEventListener('change', function () { syncModel(label); });
    if (radio && radio.checked) { hasSelected = true; syncModel(label); }
  });
  if (nextBtn && !hasSelected) nextBtn.disabled = true;

  // Step 5: "Serve everything the provider provides" is the default; only
  // opening "Customize" reveals the optional field overrides.
  var serveRadios = document.querySelectorAll('[data-ai-wz-serve-mode]');
  var customServing = document.querySelector('[data-ai-wz-custom-serving]');
  function syncServingMode() {
    if (!customServing) return;
    var selected = Array.prototype.find.call(serveRadios, function (radio) { return radio.checked; });
    customServing.open = !!(selected && selected.value === 'custom');
  }
  serveRadios.forEach(function (radio) { radio.addEventListener('change', syncServingMode); });
  syncServingMode();

  // Step 5: the custom context window only applies in "Set my own" mode.
  var customContext = document.getElementById('ai-wz-custom-context');
  document.querySelectorAll('input[name="context_mode"]').forEach(function (radio) {
    radio.addEventListener('change', function () {
      if (customContext) customContext.hidden = !(radio.value === 'custom' && radio.checked);
    });
  });
})();

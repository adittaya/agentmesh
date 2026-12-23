/* AgentMesh — AI infrastructure page behaviours (external for CSP). */
(function () {
  // Custom provider form: derive the provider id from the display name and
  // auto-fill the connection settings from the base URL (server-side inference).
  var cpForm = document.querySelector('[data-ai-custom-form]');
  if (cpForm) {
    var cpName = cpForm.querySelector('[data-ai-cp-name]');
    var cpBase = cpForm.querySelector('[data-ai-cp-base]');
    var cpIdPreview = cpForm.querySelector('[data-ai-cp-id-preview]');
    var cpDetected = cpForm.querySelector('[data-ai-cp-detected]');
    var cpAdvanced = cpForm.querySelector('[data-ai-cp-advanced]');
    var cpAdapter = cpForm.querySelector('[data-ai-cp-adapter]');
    var cpPath = cpForm.querySelector('[data-ai-cp-path]');
    var cpAuthHeader = cpForm.querySelector('[data-ai-cp-auth-header]');
    var cpAuthScheme = cpForm.querySelector('[data-ai-cp-auth-scheme]');
    var cpOperations = cpForm.querySelector('[data-ai-cp-operations]');
    var cpStreaming = cpForm.querySelector('[data-ai-cp-streaming]');

    function slugifyId(value) {
      return String(value || '').toLowerCase().replace(/[^a-z0-9]+/g, '-').replace(/^-+|-+$/g, '').slice(0, 40);
    }
    function syncIdPreview() {
      if (!cpIdPreview || !cpName) return;
      var derived = slugifyId(cpName.value);
      cpIdPreview.textContent = derived
        ? 'Provider id will be: ' + derived
        : 'Provider id is generated from this name.';
    }
    if (cpName) cpName.addEventListener('input', syncIdPreview);
    syncIdPreview();

    var inferTimer = null;
    function inferConfig() {
      if (!cpBase) return;
      var base = cpBase.value.trim();
      if (!base) return;
      if (inferTimer) clearTimeout(inferTimer);
      inferTimer = setTimeout(function () {
        var url = '/ai/providers/infer-config?base_url=' + encodeURIComponent(base) +
          '&name=' + encodeURIComponent(cpName ? cpName.value : '');
        fetch(url).then(function (r) { return r.json(); }).then(function (cfg) {
          if (!cfg || typeof cfg !== 'object') return;
          if (cpAdapter && cfg.adapter) {
            var hasOption = Array.prototype.some.call(cpAdapter.options, function (o) { return o.value === cfg.adapter; });
            if (hasOption) cpAdapter.value = cfg.adapter;
          }
          if (cpPath && cfg.models_path) cpPath.value = cfg.models_path;
          if (cpAuthHeader && cfg.auth_header) cpAuthHeader.value = cfg.auth_header;
          if (cpAuthScheme) cpAuthScheme.value = cfg.auth_scheme || '';
          if (cpOperations && cfg.operations && cfg.operations.length) cpOperations.value = cfg.operations.join(', ');
          if (cpStreaming) cpStreaming.checked = cfg.streaming !== false;
          if (cpDetected) {
            var label = cfg.adapter === 'gemini' ? 'Gemini' : (cfg.adapter === 'anthropic' ? 'Anthropic' : 'OpenAI-compatible');
            cpDetected.textContent = cfg.known
              ? 'Detected ' + label + ' · ' + (cfg.auth_header || 'auth') + (cfg.auth_scheme ? ' ' + cfg.auth_scheme : '') + ' · scans ' + (cfg.models_path || '/models')
              : (cfg.message || 'Review the connection settings below.');
          }
          // Unknown/localhost hosts: surface the settings so they can be confirmed.
          if (cpAdvanced && cfg.known === false) cpAdvanced.open = true;
        }).catch(function () { /* inference is best-effort */ });
      }, 350);
    }
    if (cpBase) {
      cpBase.addEventListener('input', inferConfig);
      cpBase.addEventListener('blur', inferConfig);
    }
  }

  // Live slug previews: show the profile id a name will produce (clash-aware),
  // for both the manual-create form and the duplicate form.
  function wireSlugPreview(nameSel, previewSel, slugSel) {
    var nameEl = document.querySelector(nameSel);
    var previewEl = document.querySelector(previewSel);
    var slugEl = slugSel ? document.querySelector(slugSel) : null;
    if (!nameEl || !previewEl) return;
    var timer = null;
    function update() {
      var value = nameEl.value.trim();
      if (!value) { previewEl.textContent = 'Profile id is generated from this name.'; return; }
      if (timer) clearTimeout(timer);
      timer = setTimeout(function () {
        fetch('/ai/profiles/suggest-slug?name=' + encodeURIComponent(value))
          .then(function (r) { return r.json(); })
          .then(function (data) {
            if (data && data.slug) {
              previewEl.textContent = 'Profile id will be: ' + data.slug;
              if (slugEl && !slugEl.value) slugEl.placeholder = data.slug;
            }
          })
          .catch(function () { /* best-effort */ });
      }, 350);
    }
    nameEl.addEventListener('input', update);
    update();
  }
  wireSlugPreview('[data-ai-manual-name]', '[data-ai-manual-slug-preview]', '[data-ai-manual-slug]');
  wireSlugPreview('[data-ai-dup-name]', '[data-ai-dup-slug-preview]', '[data-ai-dup-slug]');

  // Bare-profile "Complete setup": filter models to the chosen provider and
  // enable the submit only when both a provider and a model are picked.
  var setupForm = document.querySelector('[data-ai-complete-setup]');
  if (setupForm) {
    var setupProvider = setupForm.querySelector('[data-ai-setup-provider]');
    var setupModel = setupForm.querySelector('[data-ai-setup-model]');
    var setupHint = setupForm.querySelector('[data-ai-setup-model-hint]');
    var setupSubmit = setupForm.querySelector('[data-ai-setup-submit]');
    function syncSetup() {
      var provider = setupProvider ? setupProvider.value : '';
      var visible = 0;
      if (setupModel) {
        Array.prototype.forEach.call(setupModel.options, function (option) {
          if (!option.value) return;
          var match = !provider || option.dataset.provider === provider;
          option.hidden = !match;
          option.disabled = !match;
          if (match) visible += 1;
        });
        if (setupModel.selectedOptions[0] && setupModel.selectedOptions[0].disabled) setupModel.value = '';
      }
      if (setupHint) {
        setupHint.textContent = !provider
          ? 'Choose a provider to see its scanned models.'
          : (visible ? visible + ' scanned model(s) available.' : 'No scanned models for this provider yet — scan it from the Providers page.');
      }
      if (setupSubmit) setupSubmit.disabled = !(provider && setupModel && setupModel.value);
    }
    if (setupProvider) setupProvider.addEventListener('change', syncSetup);
    if (setupModel) setupModel.addEventListener('change', syncSetup);
    syncSetup();
  }

  // Provider/type toggle for the instance creation form.
  var typeSelect = document.getElementById('ai-instance-type');
  var providerOnly = document.querySelector('[data-ai-provider-only]');
  var universalOnly = document.querySelector('[data-ai-universal-only]');
  function syncType() {
    if (!typeSelect) return;
    var universal = typeSelect.value === 'universal';
    if (providerOnly) providerOnly.hidden = universal;
    if (universalOnly) universalOnly.hidden = !universal;
  }
  if (typeSelect) { typeSelect.addEventListener('change', syncType); syncType(); }

  // Keep the add-key form action aligned with the selected provider.
  var keyProvider = document.querySelector('[data-ai-credential-provider]');
  var keyForm = document.getElementById('ai-credential-add-form');
  if (keyProvider && keyForm) {
    keyProvider.addEventListener('change', function () {
      keyForm.action = '/ai/providers/' + encodeURIComponent(keyProvider.value) + '/credentials';
    });
  }

  // Profile form: scope the model and credential choices to the provider.
  var profileProvider = document.querySelector('[data-ai-profile-provider]');
  var profileModel = document.querySelector('[data-ai-profile-model]');
  var profileCredential = document.querySelector('[data-ai-profile-credential]');
  function syncProfileOptions() {
    if (!profileProvider) return;
    var chosen = profileProvider.value;
    [profileModel, profileCredential].forEach(function (select) {
      if (!select) return;
      var firstMatch = '';
      Array.prototype.forEach.call(select.options, function (option) {
        var provider = option.dataset.provider || '';
        var match = !provider || provider === chosen;
        option.hidden = !match;
        option.disabled = !match;
        if (match && !firstMatch) firstMatch = option.value;
      });
      if (select.selectedOptions[0] && select.selectedOptions[0].disabled) {
        select.value = firstMatch;
      }
    });
  }
  if (profileProvider) {
    profileProvider.addEventListener('change', syncProfileOptions);
    syncProfileOptions();
  }

  // Profile detail: reveal the custom context field only for "Set my own".
  var pdContextField = document.getElementById('ai-pd-custom-context');
  if (pdContextField) {
    document.querySelectorAll('input[name="context_mode"]').forEach(function (radio) {
      radio.addEventListener('change', function () {
        var chosen = document.querySelector('input[name="context_mode"]:checked');
        pdContextField.hidden = !(chosen && chosen.value === 'custom');
      });
    });
  }

  // Catalog filters: AND across filter kinds, OR within a kind.
  var catalogSearch = document.querySelector('[data-ai-catalog-search]');
  if (catalogSearch) {
    var scope = catalogSearch.closest('[data-search-scope]');
    var selects = Array.prototype.slice.call(scope.querySelectorAll('[data-ai-catalog-select]'));
    var flags = Array.prototype.slice.call(scope.querySelectorAll('[data-ai-catalog-flag]'));
    var rows = Array.prototype.slice.call(scope.querySelectorAll('[data-ai-catalog-row]'));
    var empty = scope.querySelector('[data-ai-catalog-empty]');
    function apply() {
      var term = catalogSearch.value.trim().toLowerCase();
      var chosen = {};
      selects.forEach(function (el) { if (el.value) chosen[el.dataset.aiCatalogSelect] = el.value; });
      var requiredFlags = flags.filter(function (el) { return el.checked; }).map(function (el) { return el.dataset.aiCatalogFlag; });
      var visible = 0;
      rows.forEach(function (row) {
        var ok = !term || (row.dataset.searchText || '').toLowerCase().indexOf(term) >= 0;
        ok = ok && (!chosen.provider || row.dataset.provider === chosen.provider);
        ok = ok && (!chosen.capability || (' ' + row.dataset.capabilities + ' ').indexOf(' ' + chosen.capability + ' ') >= 0);
        ok = ok && (!chosen.enabled || row.dataset.enabled === chosen.enabled);
        ok = ok && (!chosen.context || Number(row.dataset.context || 0) >= Number(chosen.context));
        ok = ok && (!chosen.pricing || (chosen.pricing === 'free' ? Number(row.dataset.price || 0) === 0 : Number(row.dataset.price || 0) > 0));
        ok = ok && (!chosen.input_modality || (' ' + (row.dataset.inputModalities || '') + ' ').indexOf(' ' + chosen.input_modality + ' ') >= 0);
        ok = ok && (!chosen.output_modality || (' ' + (row.dataset.outputModalities || '') + ' ').indexOf(' ' + chosen.output_modality + ' ') >= 0);
        requiredFlags.forEach(function (flag) {
          var key = flag === 'tool_calling' ? 'tool' : flag;
          ok = ok && row.dataset[key] === 'true';
        });
        row.hidden = !ok;
        if (ok) visible += 1;
      });
      if (empty) empty.hidden = visible > 0;
    }
    catalogSearch.addEventListener('input', apply);
    selects.forEach(function (el) { el.addEventListener('change', apply); });
    flags.forEach(function (el) { el.addEventListener('change', apply); });
  }

  // Variety editor: add and remove rows inside each model's variant form.
  function variantRow() {
    var row = document.createElement('div');
    row.className = 'ai-variant-row';
    row.setAttribute('data-ai-variant-row', '');
    var id = document.createElement('input');
    id.className = 'input';
    id.name = 'variant_id';
    id.placeholder = 'id (e.g. high, thinking)';
    id.setAttribute('aria-label', 'Variety id');
    var label = document.createElement('input');
    label.className = 'input';
    label.name = 'variant_label';
    label.placeholder = 'Label shown in the UI';
    label.setAttribute('aria-label', 'Variety label');
    var params = document.createElement('input');
    params.className = 'input mono';
    params.name = 'variant_params';
    params.placeholder = '{"reasoning_effort":"high"}';
    params.setAttribute('aria-label', 'Variety option patch (JSON)');
    var remove = document.createElement('button');
    remove.type = 'button';
    remove.className = 'btn btn-sm btn-danger';
    remove.setAttribute('data-ai-variant-remove', '');
    remove.setAttribute('aria-label', 'Remove variety');
    remove.textContent = 'Remove';
    row.appendChild(id);
    row.appendChild(label);
    row.appendChild(params);
    row.appendChild(remove);
    return row;
  }
  document.addEventListener('click', function (event) {
    var addBtn = event.target.closest('[data-ai-variant-add]');
    if (addBtn) {
      var form = addBtn.closest('form');
      var container = form ? form.querySelector('[data-ai-variant-rows]') : null;
      if (container) container.appendChild(variantRow());
      return;
    }
    var removeBtn = event.target.closest('[data-ai-variant-remove]');
    if (removeBtn) {
      var target = removeBtn.closest('[data-ai-variant-row]');
      if (target) target.remove();
    }
  });
})();

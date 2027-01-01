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

  // Duplicate profile: show the chosen model's provider-advertised RPM/RPD as
  // placeholders so the admin can copy them straight into the copy's limits.
  var dupModel = document.querySelector('[data-ai-dup-model]');
  if (dupModel) {
    var dupRpm = document.querySelector('[data-ai-dup-rpm]');
    var dupRpd = document.querySelector('[data-ai-dup-rpd]');
    var dupHint = document.querySelector('[data-ai-dup-hint]');
    function syncDupHint() {
      var selected = dupModel.selectedOptions[0];
      var rpm = selected ? selected.dataset.rpm || '' : '';
      var rpd = selected ? selected.dataset.rpd || '' : '';
      if (dupRpm) dupRpm.placeholder = rpm || '∞';
      if (dupRpd) dupRpd.placeholder = rpd || '∞';
      if (dupHint) {
        dupHint.textContent = (rpm || rpd)
          ? 'Provider-advertised hint: ' + (rpm || '?') + ' RPM / ' + (rpd || '?') + ' RPD per account. Blank still means unlimited.'
          : 'Per-(credential, model) ceiling; blank = unlimited.';
      }
    }
    dupModel.addEventListener('change', syncDupHint);
    syncDupHint();
  }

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
})();

// ── Bulk delete for AI credentials (form-associated controls) ─────────────
(function () {
  function setupBulkDelete(selectAllId, bulkDeleteBtnId, formId) {
    var form = document.getElementById(formId);
    if (!form) return;

    // form.elements includes controls associated with the form through their
    // HTML form="..." attribute, even when they are outside the form element.
    // This avoids invalid nested forms around each row's individual delete action.
    var checkboxes = Array.prototype.filter.call(form.elements, function (el) {
      return el.classList && el.classList.contains('cred-checkbox');
    });
    var selectAll = document.getElementById(selectAllId);
    var bulkDeleteBtn = document.getElementById(bulkDeleteBtnId);
    if (!checkboxes.length) return;

    function updateCounts() {
      var checked = checkboxes.filter(function (cb) { return cb.checked; }).length;
      var total = checkboxes.length;
      if (selectAll) {
        selectAll.checked = checked > 0 && checked === total;
        selectAll.indeterminate = checked > 0 && checked < total;
      }
      if (bulkDeleteBtn) {
        bulkDeleteBtn.disabled = checked === 0;
      }
    }

    if (selectAll) {
      selectAll.addEventListener('change', function () {
        var checked = selectAll.checked;
        checkboxes.forEach(function (cb) { cb.checked = checked; });
        updateCounts();
      });
    }

    checkboxes.forEach(function (cb) {
      cb.addEventListener('change', updateCounts);
    });

    updateCounts();
  }

  setupBulkDelete('select-all-ai-creds', 'ai-bulk-delete-submit', 'ai-bulk-delete-form');
  setupBulkDelete('select-all-creds', 'bulk-delete-submit', 'ai-provider-bulk-delete-form');
})();

// ── POST action with CSRF (for toggle, validate, delete buttons) ──────────
function postAction(button) {
  var url = button.dataset.action;
  var csrf = button.dataset.csrf;
  if (!confirm(button.dataset.confirm || 'Are you sure?')) return;
  fetch(url, {
    method: 'POST',
    headers: {
      'Content-Type': 'application/x-www-form-urlencoded',
    },
    body: 'csrf_token=' + encodeURIComponent(csrf),
  }).then(function (r) {
    if (r.ok) window.location.reload();
  });
}

// ── Delete a single credential with confirmation ──────────────────────────
function deleteCredential(button) {
  var url = button.dataset.action;
  var csrf = button.dataset.csrf;
  if (!confirm('Remove this key? Agents using it will stop working until replaced.')) return;
  fetch(url, {
    method: 'POST',
    headers: {
      'Content-Type': 'application/x-www-form-urlencoded',
    },
    body: 'csrf_token=' + encodeURIComponent(csrf),
  }).then(function (r) {
    if (r.ok) window.location.reload();
  });
}

/* AgentMesh — model detail tabs (external for CSP). */
(function () {
  // Tab switching for the model detail page.
  var tabs = document.querySelectorAll('[data-ai-detail-tab]');
  var panels = document.querySelectorAll('[data-ai-detail-panel]');
  tabs.forEach(function (tab) {
    tab.addEventListener('click', function () {
      var target = tab.dataset.aiDetailTab;
      tabs.forEach(function (other) {
        var active = other === tab;
        other.classList.toggle('is-active', active);
        other.setAttribute('aria-selected', active ? 'true' : 'false');
      });
      panels.forEach(function (panel) {
        panel.hidden = panel.dataset.aiDetailPanel !== target;
      });
    });
  });
})();

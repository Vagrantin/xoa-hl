// Classic script, loaded before the stylesheets: the page takes the XO appearance around it.
// Copies the XO theme attributes from the parent page, else reads the stored choice like XO does.
(function () {
  var root = document.documentElement
  var names = ['data-xhl-theme', 'data-xhl-mode', 'data-xhl-scheme']
  function host() {
    try { return window.parent !== window ? window.parent.document.documentElement : null } catch (_) { return null }
  }
  function apply() {
    var parent = host(), value = {}
    if (parent && parent.getAttribute('data-xhl-theme')) {
      names.forEach(function (name) { root.setAttribute(name, parent.getAttribute(name) || '') })
    } else {
      try { value = JSON.parse(localStorage.getItem('xoa-hl.appearance.v1')) || {} } catch (_) {}
      var theme = ['arctic', 'graphite', 'alpine', 'horizon'].indexOf(value.theme) >= 0 ? value.theme : 'arctic'
      var mode = ['system', 'light', 'dark'].indexOf(value.mode) >= 0 ? value.mode : 'system'
      var dark = mode === 'dark' || (mode === 'system' && window.matchMedia && window.matchMedia('(prefers-color-scheme: dark)').matches)
      root.setAttribute('data-xhl-theme', theme); root.setAttribute('data-xhl-mode', mode)
      root.setAttribute('data-xhl-scheme', dark ? 'dark' : 'light')
    }
    root.style.colorScheme = root.getAttribute('data-xhl-scheme') === 'dark' ? 'dark' : 'light'
  }
  apply()
  // A theme change in the XO profile applies here at once.
  var parent = host()
  if (parent && window.MutationObserver) new MutationObserver(apply).observe(parent, { attributes: true, attributeFilter: names })
})()

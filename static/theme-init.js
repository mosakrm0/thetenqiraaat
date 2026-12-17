(function () {
  'use strict';
  try {
    var saved = localStorage.getItem('qiraat-theme');
    if (saved === 'dark' || saved === 'light') {
      document.documentElement.dataset.theme = saved;
    }
  } catch {}
})();

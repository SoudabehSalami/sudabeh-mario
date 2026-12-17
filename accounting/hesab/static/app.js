// Small helpers: number formatting, dynamic line rows, live totals.
(function () {
  const fa = '۰۱۲۳۴۵۶۷۸۹', ar = '٠١٢٣٤٥٦٧٨٩';
  function toEn(s) {
    return String(s || '').replace(/[۰-۹]/g, d => fa.indexOf(d)).replace(/[٠-٩]/g, d => ar.indexOf(d))
      .replace(/٫/g, '.');
  }
  function num(v) { const n = parseFloat(toEn(v).replace(/[,٬،\s]/g, '')); return isNaN(n) ? 0 : n; }
  function fmt(n, d) { return n.toLocaleString('en-US', { minimumFractionDigits: d || 0, maximumFractionDigits: d || 0 }); }
  window.hesab = { num, fmt };

  // thousand separators on blur for money inputs
  document.addEventListener('focusout', e => {
    const el = e.target;
    if (!el.matches || !el.matches('input.money')) return;
    const raw = toEn(el.value).replace(/[,٬،\s]/g, '');
    if (raw === '' || isNaN(Number(raw))) return;
    const parts = raw.split('.');
    parts[0] = Number(parts[0]).toLocaleString('en-US');
    el.value = parts.join('.');
  });

  // add / remove line rows
  document.addEventListener('click', e => {
    const add = e.target.closest('[data-add-row]');
    if (add) {
      const tbody = document.querySelector(add.dataset.addRow);
      const tpl = tbody.querySelector('tr');
      const row = tpl.cloneNode(true);
      row.querySelectorAll('input').forEach(i => { i.value = ''; });
      row.querySelectorAll('select').forEach(s => { s.selectedIndex = 0; });
      tbody.appendChild(row);
      document.dispatchEvent(new Event('lines-changed'));
    }
    const del = e.target.closest('[data-del-row]');
    if (del) {
      const tbody = del.closest('tbody');
      if (tbody.querySelectorAll('tr').length > 1) del.closest('tr').remove();
      document.dispatchEvent(new Event('lines-changed'));
    }
  });

  // confirm dangerous actions
  document.addEventListener('submit', e => {
    const b = e.submitter;
    if (b && b.dataset.confirm && !confirm(b.dataset.confirm)) e.preventDefault();
  });
})();

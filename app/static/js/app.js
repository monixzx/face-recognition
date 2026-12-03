// Global frontend utilities: theme management, CSRF helper, dynamic cascade dropdowns, sidebar toggle

window.SRRL = window.SRRL || {};

SRRL.getCsrfToken = function () {
  const meta = document.querySelector('meta[name="csrf-token"]');
  return meta ? meta.getAttribute('content') : '';
};

SRRL.fetchJson = async function (url, options = {}) {
  const headers = Object.assign(
    {
      'Content-Type': 'application/json',
      'X-CSRFToken': SRRL.getCsrfToken(),
    },
    options.headers || {}
  );
  const resp = await fetch(url, Object.assign({}, options, { headers }));
  const data = await resp.json().catch(() => ({ ok: false, message: 'Unexpected server response.' }));
  return { ok: resp.ok, status: resp.status, data };
};

SRRL.escapeHtml = function (value) {
  return String(value ?? '')
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;')
    .replace(/'/g, '&#39;');
};

// ---------------------------------------------------------------------------
// Theme Management (Light / Dark / System Default)
// ---------------------------------------------------------------------------
SRRL.Theme = (function () {
  const VALID = new Set(['light', 'dark', 'system']);
  const mql = window.matchMedia ? window.matchMedia('(prefers-color-scheme: dark)') : null;

  function getContext() {
    return window.__SRRL_THEME_CTX__ || {
      authenticated: false,
      storageKey: 'srrl_theme_guest',
      serverPref: 'system',
    };
  }

  function resolveTheme(pref) {
    if (pref === 'light' || pref === 'dark') return pref;
    return mql && mql.matches ? 'dark' : 'light';
  }

  function getCurrentPref() {
    const ctx = getContext();
    let stored = null;
    try {
      stored = localStorage.getItem(ctx.storageKey);
    } catch (_) {
      stored = null;
    }
    if (ctx.authenticated && VALID.has(ctx.serverPref)) {
      return ctx.serverPref;
    }
    if (VALID.has(stored)) {
      return stored;
    }
    return 'system';
  }

  function updateThemeControls(pref, resolved) {
    const labelMap = {
      light: '☀️ Light',
      dark: '🌙 Dark',
      system: '💻 System',
    };
    document.querySelectorAll('[data-theme-current-label]').forEach((el) => {
      el.textContent = labelMap[pref] || labelMap.system;
    });
    document.querySelectorAll('.theme-option-btn').forEach((btn) => {
      const active = btn.getAttribute('data-theme-value') === pref;
      btn.classList.toggle('active', active);
      btn.setAttribute('aria-pressed', active ? 'true' : 'false');
    });
    document.documentElement.setAttribute('data-bs-theme', resolved);
    document.documentElement.setAttribute('data-theme-pref', pref);
  }

  function apply(pref, persistServer) {
    const cleanPref = VALID.has(pref) ? pref : 'system';
    const ctx = getContext();
    ctx.serverPref = cleanPref;

    try {
      localStorage.setItem(ctx.storageKey, cleanPref);
    } catch (_) {}

    const resolved = resolveTheme(cleanPref);
    updateThemeControls(cleanPref, resolved);

    window.dispatchEvent(new CustomEvent('srrl:themechange', {
      detail: { pref: cleanPref, resolved },
    }));

    if (persistServer && ctx.authenticated) {
      SRRL.fetchJson('/auth/theme', {
        method: 'POST',
        body: JSON.stringify({ theme: cleanPref }),
      }).catch(() => {});
    }
  }

  function getChartPalette() {
    const isDark = document.documentElement.getAttribute('data-bs-theme') === 'dark';
    return {
      isDark,
      textColor: isDark ? '#cbd5e1' : '#334155',
      gridColor: isDark ? 'rgba(148, 163, 184, 0.14)' : 'rgba(15, 23, 42, 0.08)',
      cardBorder: isDark ? '#111a2e' : '#ffffff',
    };
  }

  function init() {
    const pref = getCurrentPref();
    const resolved = resolveTheme(pref);
    updateThemeControls(pref, resolved);

    document.querySelectorAll('.theme-option-btn').forEach((btn) => {
      btn.addEventListener('click', () => {
        const chosen = btn.getAttribute('data-theme-value');
        apply(chosen, true);
      });
    });

    if (mql) {
      const onSystemChange = () => {
        const currentPref = getCurrentPref();
        if (currentPref === 'system') {
          const nextResolved = resolveTheme('system');
          updateThemeControls('system', nextResolved);
          window.dispatchEvent(new CustomEvent('srrl:themechange', {
            detail: { pref: 'system', resolved: nextResolved },
          }));
        }
      };
      if (mql.addEventListener) {
        mql.addEventListener('change', onSystemChange);
      } else if (mql.addListener) {
        mql.addListener(onSystemChange);
      }
    }
  }

  return { init, apply, getCurrentPref, resolveTheme, getChartPalette };
})();

// ---------------------------------------------------------------------------
// Legacy Static Filter Helper (kept for compatibility across forms)
// ---------------------------------------------------------------------------
SRRL.bindClassSectionFilter = function (classSelectId, sectionSelectId, includeEmptyLabel) {
  const classEl = document.getElementById(classSelectId);
  const sectionEl = document.getElementById(sectionSelectId);
  if (!classEl || !sectionEl) return;

  const filterSections = () => {
    const selectedClass = classEl.value;
    const options = Array.from(sectionEl.options);
    let firstVisibleValue = '';
    let currentStillValid = false;

    options.forEach((opt) => {
      const optClass = opt.getAttribute('data-class-id');
      if (!optClass) {
        opt.hidden = false;
        return;
      }
      const matches = !selectedClass || optClass === selectedClass;
      opt.hidden = !matches;
      opt.disabled = !matches;
      if (matches) {
        if (!firstVisibleValue) firstVisibleValue = opt.value;
        if (opt.value === sectionEl.value) currentStillValid = true;
      }
    });

    if (!currentStillValid) {
      sectionEl.value = includeEmptyLabel ? '' : firstVisibleValue;
    }
  };

  classEl.addEventListener('change', filterSections);
  filterSections();
};

// ---------------------------------------------------------------------------
// Reusable AJAX Cascade Dropdown Helpers
// ---------------------------------------------------------------------------
SRRL.populateSelect = function (selectEl, items, placeholder, preserveValue) {
  if (!selectEl) return '';
  const prev = preserveValue !== undefined ? String(preserveValue) : selectEl.value;
  selectEl.innerHTML = '';

  const emptyOpt = document.createElement('option');
  emptyOpt.value = '';
  emptyOpt.textContent = placeholder;
  selectEl.appendChild(emptyOpt);

  const seen = new Set();
  let matchedPrev = false;
  items.forEach((item) => {
    const val = String(item.value);
    if (seen.has(val)) return;
    seen.add(val);
    const opt = document.createElement('option');
    opt.value = val;
    opt.textContent = item.label;
    if (val === prev) matchedPrev = true;
    selectEl.appendChild(opt);
  });

  selectEl.value = matchedPrev ? prev : '';
  return selectEl.value;
};

SRRL.loadDynamicClasses = async function (sessionSelectEl, classSelectEl, sectionSelectEl, opts = {}) {
  if (!classSelectEl) return;
  const sessId = sessionSelectEl ? sessionSelectEl.value : '';
  const preserveClass = opts.preserveClass;
  if (sessionSelectEl && !sessId && opts.requireSession) {
    SRRL.populateSelect(classSelectEl, [], opts.classPlaceholder || 'Select Academic Session first', '');
    classSelectEl.disabled = true;
    if (sectionSelectEl) {
      SRRL.populateSelect(sectionSelectEl, [], opts.sectionPlaceholder || 'Select Class first', '');
      sectionSelectEl.disabled = true;
    }
    return;
  }

  classSelectEl.disabled = true;
  classSelectEl.innerHTML = '<option value="">Loading classes...</option>';
  const url = sessId
    ? `/attendance/api/filters/classes?academic_session_id=${encodeURIComponent(sessId)}`
    : '/attendance/api/filters/classes';

  const { ok, data } = await SRRL.fetchJson(url, { method: 'GET' }).catch(() => ({ ok: false, data: {} }));
  const classes = ok && data.ok ? data.classes || [] : [];
  const items = classes.map((c) => ({ value: c.id, label: c.name }));
  const emptyText = items.length ? (opts.classPlaceholder || 'All Classes') : 'No classes available';
  SRRL.populateSelect(classSelectEl, items, emptyText, preserveClass);
  classSelectEl.disabled = items.length === 0;

  if (sectionSelectEl) {
    await SRRL.loadDynamicSections(classSelectEl, sectionSelectEl, opts);
  }
};

SRRL.loadDynamicSections = async function (classSelectEl, sectionSelectEl, opts = {}) {
  if (!sectionSelectEl) return;
  const classId = classSelectEl ? classSelectEl.value : '';
  if (!classId) {
    SRRL.populateSelect(sectionSelectEl, [], opts.sectionPlaceholder || 'All Sections (Select Class)', '');
    sectionSelectEl.disabled = true;
    return;
  }

  sectionSelectEl.disabled = true;
  sectionSelectEl.innerHTML = '<option value="">Loading sections...</option>';
  const url = `/attendance/api/filters/sections?class_id=${encodeURIComponent(classId)}`;
  const { ok, data } = await SRRL.fetchJson(url, { method: 'GET' }).catch(() => ({ ok: false, data: {} }));
  const sections = ok && data.ok ? data.sections || [] : [];
  const items = sections.map((s) => ({ value: s.id, label: `Section ${s.name}` }));
  const emptyText = items.length ? (opts.sectionPlaceholder || 'All Sections') : 'No sections available';
  SRRL.populateSelect(sectionSelectEl, items, emptyText, opts.preserveSection);
  sectionSelectEl.disabled = items.length === 0;
};

SRRL.applyProgressBars = function (root = document) {
  root.querySelectorAll('.progress-bar[data-progress-width]').forEach((bar) => {
    const raw = Number.parseFloat(bar.getAttribute('data-progress-width') || '0');
    const clamped = Number.isFinite(raw) ? Math.max(0, Math.min(100, raw)) : 0;
    bar.style.width = `${clamped}%`;
  });
};

document.addEventListener('DOMContentLoaded', () => {
  SRRL.Theme.init();
  SRRL.applyProgressBars();

  const toggleBtn = document.getElementById('sidebarToggleBtn');
  const sidebar = document.getElementById('appSidebar');
  const backdrop = document.getElementById('sidebarBackdrop');

  if (toggleBtn && sidebar && backdrop) {
    const closeSidebar = () => {
      sidebar.classList.remove('open');
      backdrop.classList.remove('show');
    };
    toggleBtn.addEventListener('click', () => {
      sidebar.classList.toggle('open');
      backdrop.classList.toggle('show');
    });
    backdrop.addEventListener('click', closeSidebar);
  }
});

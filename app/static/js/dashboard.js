// Dynamic Attendance Dashboard Controller (AJAX Filters, KPIs, Charts, Paginated Table)

document.addEventListener('DOMContentLoaded', () => {
  const sessionEl = document.getElementById('dashSessionSelect');
  const classEl = document.getElementById('dashClassSelect');
  const sectionEl = document.getElementById('dashSectionSelect');
  const dateEl = document.getElementById('dashDateInput');
  const attSessionEl = document.getElementById('dashAttSessionSelect');
  const statusEl = document.getElementById('dashStatusSelect');
  const methodEl = document.getElementById('dashMethodSelect');
  const searchEl = document.getElementById('dashSearchInput');
  const sortByEl = document.getElementById('dashSortSelect');
  const sortDirBtn = document.getElementById('dashSortDirBtn');
  const resetBtn = document.getElementById('dashResetBtn');
  const exportBtn = document.getElementById('dashExportCsvBtn');
  const spinnerEl = document.getElementById('dashLoadingSpinner');

  const tableBody = document.getElementById('dashRecordsBody');
  const paginationNav = document.getElementById('dashPaginationNav');
  const paginationInfo = document.getElementById('dashPaginationInfo');
  const classStatsBody = document.getElementById('dashClassStatsBody');

  if (!tableBody || !sessionEl) return;

  const defaultSessionId = sessionEl.dataset.defaultSession || sessionEl.value;
  const defaultDate = dateEl ? (dateEl.dataset.defaultDate || dateEl.value) : '';

  let currentPage = 1;
  let sortDir = 'asc';
  let searchTimer = null;
  let dailyChart = null;
  let weeklyChart = null;
  let monthlyChart = null;
  let lastPayload = null;
  const initDataEl = document.getElementById('dashInitialData');
  if (initDataEl && initDataEl.dataset.initial) {
    try {
      lastPayload = JSON.parse(initDataEl.dataset.initial);
    } catch (_) {
      lastPayload = null;
    }
  }

  function setLoading(loading) {
    if (spinnerEl) spinnerEl.classList.toggle('d-none', !loading);
  }

  function statusBadge(status) {
    if (status === 'Present') return '<span class="badge badge-soft-success">Present</span>';
    if (status === 'Late') return '<span class="badge badge-soft-warning">Late</span>';
    if (status === 'Excused') return '<span class="badge badge-soft-primary">Excused</span>';
    return '<span class="badge badge-soft-danger">Absent</span>';
  }

  function buildQueryParams(includePage = true) {
    const params = new URLSearchParams();
    if (sessionEl.value) params.set('academic_session_id', sessionEl.value);
    if (classEl.value) params.set('class_id', classEl.value);
    if (sectionEl.value) params.set('section_id', sectionEl.value);
    if (dateEl.value) params.set('date', dateEl.value);
    if (attSessionEl.value) params.set('attendance_session_id', attSessionEl.value);
    if (statusEl.value) params.set('status', statusEl.value);
    if (methodEl.value) params.set('verification_method', methodEl.value);
    if (searchEl.value.trim()) params.set('q', searchEl.value.trim());
    if (includePage) {
      params.set('sort_by', sortByEl.value);
      params.set('sort_dir', sortDir);
      params.set('page', String(currentPage));
      params.set('per_page', '12');
    }
    return params;
  }

  function syncExportLink() {
    if (!exportBtn) return;
    const params = new URLSearchParams();
    if (sessionEl.value) params.set('academic_session_id', sessionEl.value);
    if (classEl.value) params.set('class_id', classEl.value);
    if (sectionEl.value) params.set('section_id', sectionEl.value);
    if (dateEl.value) params.set('date', dateEl.value);
    if (attSessionEl.value) params.set('attendance_session_id', attSessionEl.value);
    if (statusEl.value) params.set('status', statusEl.value);
    if (methodEl.value) params.set('verification_method', methodEl.value);
    if (searchEl.value.trim()) params.set('student_name', searchEl.value.trim());
    exportBtn.href = `/attendance/reports/export?${params.toString()}`;
  }

  async function refreshAttendanceSessionsDropdown(preserveId) {
    if (!attSessionEl) return;
    attSessionEl.disabled = true;
    attSessionEl.innerHTML = '<option value="">Loading sessions...</option>';
    const params = new URLSearchParams();
    if (sessionEl.value) params.set('academic_session_id', sessionEl.value);
    if (classEl.value) params.set('class_id', classEl.value);
    if (sectionEl.value) params.set('section_id', sectionEl.value);
    if (dateEl.value) params.set('date', dateEl.value);

    const { ok, data } = await SRRL.fetchJson(`/attendance/api/filters/attendance-sessions?${params.toString()}`, {
      method: 'GET',
    }).catch(() => ({ ok: false, data: {} }));

    const list = ok && data.ok ? data.sessions || [] : [];
    const items = list.map((s) => ({ value: s.id, label: s.label }));
    SRRL.populateSelect(
      attSessionEl,
      items,
      items.length ? 'All Attendance Sessions' : 'No sessions for filters',
      preserveId
    );
    attSessionEl.disabled = items.length === 0;
  }

  function renderKpis(kpis) {
    const map = {
      kpiTotalStudents: kpis.total_students,
      kpiTotalPresent: kpis.total_present,
      kpiTotalAbsent: kpis.total_absent,
      kpiTotalLate: kpis.total_late,
      kpiAttendancePct: `${kpis.attendance_pct}%`,
      kpiActiveSessions: kpis.active_sessions,
    };
    Object.entries(map).forEach(([id, val]) => {
      const el = document.getElementById(id);
      if (el) el.textContent = String(val);
    });
    const dateBadge = document.getElementById('dashDailyBadge');
    if (dateBadge && dateEl.value) dateBadge.textContent = dateEl.value;
  }

  function renderClassStats(classStats) {
    if (!classStatsBody) return;
    if (!classStats || !classStats.length) {
      classStatsBody.innerHTML = '<tr><td colspan="6" class="text-center text-muted py-4">No classes available for this selection.</td></tr>';
      return;
    }
    classStatsBody.innerHTML = '';
    classStats.forEach((row) => {
      const tr = document.createElement('tr');
      tr.innerHTML = `
        <td class="fw-semibold">
          <a href="/attendance/classes/${row.class_id}?date=${encodeURIComponent(dateEl.value || defaultDate)}" class="text-decoration-none">${SRRL.escapeHtml(row.class_name)}</a>
        </td>
        <td>${row.total_students}</td>
        <td class="text-success fw-semibold">${row.present}</td>
        <td class="text-warning fw-semibold">${row.late}</td>
        <td class="text-danger fw-semibold">${row.absent}</td>
        <td>
          <div class="d-flex align-items-center gap-2">
            <div class="progress flex-grow-1" style="height: 6px;">
              <div class="progress-bar bg-primary" style="width: ${row.attendance_pct}%;"></div>
            </div>
            <small class="fw-semibold">${row.attendance_pct}%</small>
          </div>
        </td>`;
      classStatsBody.appendChild(tr);
    });
  }

  function renderTable(records, pagination) {
    if (!records || !records.length) {
      tableBody.innerHTML = `
        <tr>
          <td colspan="11" class="text-center text-muted py-5">
            <i class="bi bi-inbox fs-3 d-block mb-2"></i>
            No attendance records match the selected filters.
          </td>
        </tr>`;
    } else {
      tableBody.innerHTML = '';
      records.forEach((rec) => {
        const tr = document.createElement('tr');
        tr.innerHTML = `
          <td><code>${SRRL.escapeHtml(rec.student_id)}</code></td>
          <td class="fw-semibold">${SRRL.escapeHtml(rec.student_name)}</td>
          <td>${SRRL.escapeHtml(rec.class_name)}</td>
          <td>${SRRL.escapeHtml(rec.section_name)}</td>
          <td class="text-nowrap">${SRRL.escapeHtml(rec.date)}</td>
          <td class="text-nowrap">${SRRL.escapeHtml(rec.check_in_time)}</td>
          <td class="text-nowrap">${SRRL.escapeHtml(rec.check_out_time || '-')}</td>
          <td class="text-nowrap small">${SRRL.escapeHtml(rec.total_duration || '-')}</td>
          <td>${statusBadge(rec.status)}</td>
          <td><span class="badge badge-soft-secondary">${SRRL.escapeHtml(rec.verification_label)}</span></td>
          <td class="small text-muted">${SRRL.escapeHtml(rec.remarks)}</td>`;
        tableBody.appendChild(tr);
      });
    }

    if (paginationInfo) {
      paginationInfo.textContent = `Showing ${records.length} of ${pagination.total} record(s) (Page ${pagination.page} of ${pagination.pages})`;
    }

    if (paginationNav) {
      paginationNav.innerHTML = '';
      if (pagination.pages > 1) {
        const addBtn = (label, targetPage, disabled, active) => {
          const li = document.createElement('li');
          li.className = `page-item ${disabled ? 'disabled' : ''} ${active ? 'active' : ''}`;
          const a = document.createElement('button');
          a.type = 'button';
          a.className = 'page-link';
          a.textContent = label;
          if (!disabled && !active) {
            a.addEventListener('click', () => {
              currentPage = targetPage;
              fetchDashboardData();
            });
          }
          li.appendChild(a);
          paginationNav.appendChild(li);
        };
        addBtn('Prev', pagination.page - 1, !pagination.has_prev, false);
        const startP = Math.max(1, pagination.page - 2);
        const endP = Math.min(pagination.pages, pagination.page + 2);
        for (let p = startP; p <= endP; p++) {
          addBtn(String(p), p, false, p === pagination.page);
        }
        addBtn('Next', pagination.page + 1, !pagination.has_next, false);
      }
    }
  }

  function renderCharts(payload) {
    if (typeof Chart === 'undefined' || !payload) return;
    const pal = SRRL.Theme.getChartPalette();

    const dailyCanvas = document.getElementById('dailyChart');
    const weeklyCanvas = document.getElementById('weeklyChart');
    const monthlyCanvas = document.getElementById('monthlyChart');

    if (dailyCanvas) {
      if (dailyChart) dailyChart.destroy();
      dailyChart = new Chart(dailyCanvas, {
        type: 'doughnut',
        data: {
          labels: payload.daily_chart.labels,
          datasets: [{
            data: payload.daily_chart.values,
            backgroundColor: ['#16a34a', '#eab308', '#dc2626', pal.isDark ? '#334155' : '#cbd5e1'],
            borderWidth: 2,
            borderColor: pal.cardBorder,
          }],
        },
        options: {
          responsive: true,
          maintainAspectRatio: false,
          plugins: { legend: { position: 'bottom', labels: { color: pal.textColor } } },
        },
      });
    }

    if (weeklyCanvas) {
      if (weeklyChart) weeklyChart.destroy();
      weeklyChart = new Chart(weeklyCanvas, {
        type: 'bar',
        data: {
          labels: payload.weekly_chart.labels,
          datasets: [
            { label: 'Present', data: payload.weekly_chart.present, backgroundColor: '#2563eb', borderRadius: 4 },
            { label: 'Late', data: payload.weekly_chart.late, backgroundColor: '#f59e0b', borderRadius: 4 },
            { label: 'Absent', data: payload.weekly_chart.absent, backgroundColor: '#ef4444', borderRadius: 4 },
          ],
        },
        options: {
          responsive: true,
          maintainAspectRatio: false,
          scales: {
            x: { ticks: { color: pal.textColor }, grid: { color: pal.gridColor } },
            y: { beginAtZero: true, ticks: { precision: 0, color: pal.textColor }, grid: { color: pal.gridColor } },
          },
          plugins: { legend: { position: 'bottom', labels: { color: pal.textColor } } },
        },
      });
    }

    if (monthlyCanvas) {
      if (monthlyChart) monthlyChart.destroy();
      monthlyChart = new Chart(monthlyCanvas, {
        type: 'line',
        data: {
          labels: payload.monthly_chart.labels,
          datasets: [{
            label: 'Attendance Rate (%)',
            data: payload.monthly_chart.rates,
            borderColor: '#3b82f6',
            backgroundColor: pal.isDark ? 'rgba(59, 130, 246, 0.22)' : 'rgba(29, 78, 216, 0.12)',
            fill: true,
            tension: 0.3,
            pointRadius: 2,
          }],
        },
        options: {
          responsive: true,
          maintainAspectRatio: false,
          scales: {
            x: { ticks: { color: pal.textColor, maxTicksLimit: 10 }, grid: { color: pal.gridColor } },
            y: { beginAtZero: true, max: 100, ticks: { color: pal.textColor }, grid: { color: pal.gridColor } },
          },
          plugins: { legend: { position: 'bottom', labels: { color: pal.textColor } } },
        },
      });
    }
  }

  function renderAll(payload) {
    lastPayload = payload;
    renderKpis(payload.kpis);
    renderClassStats(payload.class_stats);
    renderTable(payload.records, payload.pagination);
    renderCharts(payload);
    syncExportLink();
  }

  async function fetchDashboardData() {
    setLoading(true);
    syncExportLink();
    const params = buildQueryParams(true);
    const { ok, data } = await SRRL.fetchJson(`/dashboard/api/data?${params.toString()}`, { method: 'GET' })
      .catch(() => ({ ok: false, data: {} }));
    setLoading(false);
    if (ok && data.ok) {
      renderAll(data);
    }
  }

  // Interconnected Dropdown Listeners
  sessionEl.addEventListener('change', async () => {
    currentPage = 1;
    await SRRL.loadDynamicClasses(sessionEl, classEl, sectionEl, {
      requireSession: true,
      classPlaceholder: 'All Classes',
      sectionPlaceholder: 'All Sections (Select Class)',
    });
    await refreshAttendanceSessionsDropdown('');
    await fetchDashboardData();
  });

  classEl.addEventListener('change', async () => {
    currentPage = 1;
    await SRRL.loadDynamicSections(classEl, sectionEl, {
      sectionPlaceholder: 'All Sections',
    });
    await refreshAttendanceSessionsDropdown('');
    await fetchDashboardData();
  });

  sectionEl.addEventListener('change', async () => {
    currentPage = 1;
    await refreshAttendanceSessionsDropdown('');
    await fetchDashboardData();
  });

  dateEl.addEventListener('change', async () => {
    currentPage = 1;
    await refreshAttendanceSessionsDropdown('');
    await fetchDashboardData();
  });

  [attSessionEl, statusEl, methodEl, sortByEl].forEach((el) => {
    if (!el) return;
    el.addEventListener('change', () => {
      currentPage = 1;
      fetchDashboardData();
    });
  });

  if (sortDirBtn) {
    sortDirBtn.addEventListener('click', () => {
      sortDir = sortDir === 'asc' ? 'desc' : 'asc';
      sortDirBtn.innerHTML = sortDir === 'asc'
        ? '<i class="bi bi-sort-up"></i> Asc'
        : '<i class="bi bi-sort-down"></i> Desc';
      currentPage = 1;
      fetchDashboardData();
    });
  }

  if (searchEl) {
    searchEl.addEventListener('input', () => {
      clearTimeout(searchTimer);
      searchTimer = setTimeout(() => {
        currentPage = 1;
        fetchDashboardData();
      }, 280);
    });
  }

  if (resetBtn) {
    resetBtn.addEventListener('click', async () => {
      sessionEl.value = defaultSessionId;
      dateEl.value = defaultDate;
      statusEl.value = '';
      methodEl.value = '';
      searchEl.value = '';
      sortByEl.value = 'check_in_time';
      sortDir = 'asc';
      if (sortDirBtn) sortDirBtn.innerHTML = '<i class="bi bi-sort-up"></i> Asc';
      currentPage = 1;
      await SRRL.loadDynamicClasses(sessionEl, classEl, sectionEl, {
        requireSession: true,
        classPlaceholder: 'All Classes',
        sectionPlaceholder: 'All Sections (Select Class)',
      });
      await refreshAttendanceSessionsDropdown('');
      await fetchDashboardData();
    });
  }

  window.addEventListener('srrl:themechange', () => {
    if (lastPayload) renderCharts(lastPayload);
  });

  // Initial render from server-embedded payload + hydrate dropdowns
  if (lastPayload) {
    renderAll(lastPayload);
  }
  SRRL.loadDynamicClasses(sessionEl, classEl, sectionEl, {
    requireSession: true,
    classPlaceholder: 'All Classes',
    sectionPlaceholder: 'All Sections (Select Class)',
  }).then(() => refreshAttendanceSessionsDropdown(''));
});

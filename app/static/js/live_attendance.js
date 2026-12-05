// Live Automatic Webcam Attendance & Manual Verification Workflow

document.addEventListener('DOMContentLoaded', () => {
  const video = document.getElementById('liveVideo');
  const overlay = document.getElementById('liveOverlay');
  const placeholder = document.getElementById('liveCamPlaceholder');
  const startBtn = document.getElementById('startAttendanceCamBtn');
  const stopBtn = document.getElementById('stopAttendanceCamBtn');
  const scanOnceBtn = document.getElementById('scanOnceBtn');
  const autoScanToggle = document.getElementById('autoScanSwitch');
  const multiFaceToggle = document.getElementById('multiFaceSwitch');
  const detectedFacesBadge = document.getElementById('detectedFacesBadge');
  const pendingVerifyPanel = document.getElementById('pendingVerifyPanel');
  const pendingVerifyList = document.getElementById('pendingVerifyList');
  const clearPendingVerifyBtn = document.getElementById('clearPendingVerifyBtn');
  const classSelect = document.getElementById('attClassSelect');
  const sectionSelect = document.getElementById('attSectionSelect');
  const dateInput = document.getElementById('attDateInput');
  const feedAlert = document.getElementById('recognitionFeedback');
  const rosterBody = document.getElementById('attendanceRosterBody');
  const sessionBadge = document.getElementById('sessionStatusBadge');
  const cutoffLabel = document.getElementById('lateCutoffLabel');
  const closeClassInput = document.getElementById('closeClassId');
  const closeSectionInput = document.getElementById('closeSectionId');
  const closeDateInput = document.getElementById('closeDateValue');
  const closeSessionBtn = document.getElementById('closeSessionBtn');
  const fallbackFile = document.getElementById('liveFallbackUpload');

  // Verification modal elements
  const verifyModalEl = document.getElementById('manualVerifyModal');
  const verifyModal = verifyModalEl ? new bootstrap.Modal(verifyModalEl) : null;
  const verifyNameEl = document.getElementById('verifyStudentName');
  const verifyIdEl = document.getElementById('verifyStudentId');
  const verifyConfEl = document.getElementById('verifyConfidence');
  const confirmVerifyBtn = document.getElementById('confirmVerifyBtn');

  if (!rosterBody) return;

  SRRL.bindClassSectionFilter('attClassSelect', 'attSectionSelect', false);

  let stream = null;
  let autoTimer = null;
  let isScanning = false;
  let pendingCandidate = null;
  let currentSessionStatus = 'open';
  const pendingQueue = new Map();

  function escapeHtml(value) {
    return String(value ?? '')
      .replace(/&/g, '&amp;')
      .replace(/</g, '&lt;')
      .replace(/>/g, '&gt;')
      .replace(/"/g, '&quot;')
      .replace(/'/g, '&#39;');
  }

  function showFeedback(type, message) {
    feedAlert.className = `alert alert-${type} mb-3`;
    feedAlert.innerHTML = message;
  }

  function syncCloseForm() {
    closeClassInput.value = classSelect.value;
    closeSectionInput.value = sectionSelect.value;
    closeDateInput.value = dateInput.value;
  }

  function statusBadgeHtml(status, checkedOut) {
    if (status === 'Present') {
      return checkedOut
        ? '<span class="badge badge-soft-success">Present</span> <span class="badge badge-soft-primary">Checked Out</span>'
        : '<span class="badge badge-soft-success">Present</span>';
    }
    if (status === 'Late') {
      return checkedOut
        ? '<span class="badge badge-soft-warning">Late</span> <span class="badge badge-soft-primary">Checked Out</span>'
        : '<span class="badge badge-soft-warning">Late</span>';
    }
    if (status === 'Absent') return '<span class="badge badge-soft-danger">Absent</span>';
    if (status === 'Excused') return '<span class="badge badge-soft-primary">Excused</span>';
    return '<span class="badge badge-soft-secondary">Unmarked</span>';
  }

  async function loadRoster() {
    syncCloseForm();
    if (!classSelect.value || !sectionSelect.value) {
      rosterBody.innerHTML = '<tr><td colspan="8" class="text-center text-muted py-4">Select a Class and Section to load students.</td></tr>';
      return;
    }

    const url = `/attendance/api/roster?class_id=${encodeURIComponent(classSelect.value)}&section_id=${encodeURIComponent(sectionSelect.value)}&date=${encodeURIComponent(dateInput.value)}`;
    const { ok, data } = await fetch(url).then(async (r) => ({ ok: r.ok, data: await r.json() })).catch(() => ({ ok: false, data: {} }));
    if (!ok || !data.ok) {
      rosterBody.innerHTML = `<tr><td colspan="8" class="text-center text-danger py-3">${escapeHtml(data.message || 'Failed to load class roster.')}</td></tr>`;
      return;
    }

    currentSessionStatus = data.session_status;
    if (currentSessionStatus === 'closed') {
      sessionBadge.className = 'badge bg-secondary';
      sessionBadge.textContent = 'Session Closed';
      if (closeSessionBtn) closeSessionBtn.disabled = true;
    } else {
      sessionBadge.className = 'badge bg-success';
      sessionBadge.textContent = 'Session Open';
      if (closeSessionBtn) closeSessionBtn.disabled = false;
    }
    cutoffLabel.textContent = data.late_cutoff || '09:15';

    if (!data.roster.length) {
      rosterBody.innerHTML = '<tr><td colspan="8" class="text-center text-muted py-4">No active students registered in this class and section.</td></tr>';
      return;
    }

    rosterBody.innerHTML = '';
    data.roster.forEach((st) => {
      const tr = document.createElement('tr');
      const faceTag = st.alternative_only
        ? '<span class="badge badge-soft-secondary">Manual Opt-Out</span>'
        : st.has_face
          ? '<span class="badge badge-soft-primary">Face Ready</span>'
          : '<span class="badge badge-soft-warning">No Face</span>';

      const checkoutBtnHtml = st.can_checkout
        ? `<button type="button" class="btn btn-outline-primary manual-checkout-btn" data-pk="${st.student_pk}" title="Record Check-Out"><i class="bi bi-box-arrow-right"></i> Out</button>`
        : '';

      tr.innerHTML = `
        <td>${st.roll_number}</td>
        <td><code>${escapeHtml(st.student_id)}</code></td>
        <td>
          <div class="fw-semibold">${escapeHtml(st.full_name)}</div>
          <div>${faceTag}</div>
        </td>
        <td>${statusBadgeHtml(st.status, st.checked_out)}</td>
        <td class="text-nowrap">${escapeHtml(st.check_in_time)}</td>
        <td class="text-nowrap">${escapeHtml(st.check_out_time || '-')}</td>
        <td class="text-nowrap small">${escapeHtml(st.total_duration || '-')}</td>
        <td class="text-end text-nowrap">
          <div class="btn-group btn-group-sm" role="group">
            ${checkoutBtnHtml}
            <button type="button" class="btn btn-outline-success manual-mark-btn" data-pk="${st.student_pk}" data-status="Present" title="Mark Present">P</button>
            <button type="button" class="btn btn-outline-warning manual-mark-btn" data-pk="${st.student_pk}" data-status="Late" title="Mark Late">L</button>
            <button type="button" class="btn btn-outline-danger manual-mark-btn" data-pk="${st.student_pk}" data-status="Absent" title="Mark Absent">A</button>
          </div>
        </td>`;
      rosterBody.appendChild(tr);
    });

    rosterBody.querySelectorAll('.manual-mark-btn').forEach((btn) => {
      btn.addEventListener('click', () => markManual(Number(btn.dataset.pk), btn.dataset.status, 'manual_entry', null));
    });
    rosterBody.querySelectorAll('.manual-checkout-btn').forEach((btn) => {
      btn.addEventListener('click', () => performCheckout(Number(btn.dataset.pk), btn));
    });
  }

  async function performCheckout(studentPk, triggerBtn) {
    if (!studentPk) return;
    if (triggerBtn) {
      triggerBtn.disabled = true;
      triggerBtn.innerHTML = '<span class="spinner-border spinner-border-sm"></span>';
    }
    const { ok, data } = await SRRL.fetchJson('/attendance/api/checkout', {
      method: 'POST',
      body: JSON.stringify({
        student_pk: studentPk,
        date: dateInput.value,
      }),
    }).catch(() => ({ ok: false, data: { message: 'Network error while recording Check-Out.' } }));

    if (ok && data.ok) {
      showFeedback(
        'success',
        `<div class="fw-bold"><i class="bi bi-check-circle-fill me-1"></i> ${escapeHtml(data.message)}</div>` +
        `<div class="mt-1 small"><strong>${escapeHtml(data.student_name)}</strong> (<code>${escapeHtml(data.student_id)}</code>) &bull; ` +
        `Check-In: <strong>${escapeHtml(data.check_in_time)}</strong> &bull; ` +
        `Check-Out: <strong>${escapeHtml(data.check_out_time)}</strong> &bull; ` +
        `Duration: <strong>${escapeHtml(data.total_duration)}</strong></div>`
      );
      await loadRoster();
    } else {
      if (triggerBtn) {
        triggerBtn.disabled = false;
        triggerBtn.innerHTML = '<i class="bi bi-box-arrow-right"></i> Out';
      }
      showFeedback('danger', `<i class="bi bi-exclamation-octagon-fill me-1"></i> ${escapeHtml(data.message || 'Check-Out failed.')}`);
    }
  }

  async function markManual(studentPk, status, method, confidence) {
    const { ok, data } = await SRRL.fetchJson('/attendance/api/manual', {
      method: 'POST',
      body: JSON.stringify({
        student_pk: studentPk,
        status,
        date: dateInput.value,
        verification_method: method,
        confidence_score: confidence,
        allow_update: true,
      }),
    });
    if (ok && data.ok) {
      pendingQueue.delete(studentPk);
      renderPendingQueue();
      showFeedback('success', `<i class="bi bi-check-circle-fill me-1"></i> ${escapeHtml(data.message)}`);
      await loadRoster();
    } else {
      showFeedback('danger', escapeHtml(data.message || 'Could not record attendance.'));
    }
  }

  function renderPendingQueue() {
    if (!pendingVerifyPanel || !pendingVerifyList) return;
    if (pendingQueue.size === 0) {
      pendingVerifyPanel.classList.add('d-none');
      pendingVerifyList.innerHTML = '';
      return;
    }

    pendingVerifyPanel.classList.remove('d-none');
    pendingVerifyList.innerHTML = '';
    pendingQueue.forEach((item) => {
      const row = document.createElement('div');
      row.className = 'd-flex flex-wrap justify-content-between align-items-center gap-2 bg-white border rounded p-2';
      const pct = Math.round((item.confidence || 0) * 100);
      row.innerHTML = `
        <div class="small">
          <strong>${escapeHtml(item.student_name)}</strong>
          <code>${escapeHtml(item.student_id)}</code>
          <span class="badge bg-warning text-dark ms-1">${pct}%</span>
        </div>
        <div class="btn-group btn-group-sm">
          <button type="button" class="btn btn-success queue-verify-btn" data-pk="${item.student_pk}" data-status="Present">Present</button>
          <button type="button" class="btn btn-warning queue-verify-btn" data-pk="${item.student_pk}" data-status="Late">Late</button>
          <button type="button" class="btn btn-outline-secondary queue-dismiss-btn" data-pk="${item.student_pk}" title="Dismiss">&times;</button>
        </div>`;
      pendingVerifyList.appendChild(row);
    });

    pendingVerifyList.querySelectorAll('.queue-verify-btn').forEach((btn) => {
      btn.addEventListener('click', () => {
        const pk = Number(btn.dataset.pk);
        const queued = pendingQueue.get(pk);
        markManual(pk, btn.dataset.status, 'face_manual_verified', queued ? queued.confidence : null);
      });
    });

    pendingVerifyList.querySelectorAll('.queue-dismiss-btn').forEach((btn) => {
      btn.addEventListener('click', () => {
        pendingQueue.delete(Number(btn.dataset.pk));
        renderPendingQueue();
      });
    });
  }

  function drawFaceOverlays(faces, sourceDims) {
    if (!overlay) return;
    const width = video.videoWidth || (sourceDims && sourceDims.width) || 640;
    const height = video.videoHeight || (sourceDims && sourceDims.height) || 480;
    overlay.width = width;
    overlay.height = height;
    const ctx = overlay.getContext('2d');
    ctx.clearRect(0, 0, width, height);

    if (!Array.isArray(faces) || !faces.length) return;

    ctx.font = '600 13px Inter, -apple-system, BlinkMacSystemFont, sans-serif';
    faces.forEach((face) => {
      if (!face || !face.bbox) return;
      const [x, y, w, h] = face.bbox;
      let color = '#ef4444';
      let label = 'Unrecognized';
      const pct = Math.round((face.confidence || 0) * 100);

      if (face.status === 'marked') {
        color = '#22c55e';
        label = `${face.student_name} (${face.attendance_status || 'Present'} • ${pct}%)`;
      } else if (face.status === 'already_checked_out') {
        color = '#3b82f6';
        label = `${face.student_name} (Checked Out)`;
      } else if (face.status === 'already_marked') {
        color = '#0ea5e9';
        label = `${face.student_name} (Checked In)`;
      } else if (face.status === 'needs_verification') {
        color = '#f59e0b';
        label = `Verify: ${face.student_name} (${pct}%)`;
      } else if (face.status === 'low_quality') {
        color = '#94a3b8';
        label = 'Unclear / Blurry';
      }

      ctx.strokeStyle = color;
      ctx.lineWidth = 3;
      ctx.strokeRect(x, y, w, h);

      const textMetrics = ctx.measureText(label);
      const padX = 6;
      const pillW = Math.min(textMetrics.width + padX * 2, Math.max(w, 160));
      const pillH = 22;
      const pillX = Math.max(0, Math.min(x, width - pillW));
      const pillY = y >= pillH + 2 ? y - pillH - 2 : y + 2;

      ctx.fillStyle = color;
      ctx.fillRect(pillX, pillY, pillW, pillH);
      ctx.fillStyle = face.status === 'needs_verification' ? '#0f172a' : '#ffffff';
      ctx.fillText(label, pillX + padX, pillY + 15, pillW - padX * 2);
    });
  }

  async function recognizeFrame(frameDataUrl) {
    if (isScanning) return;
    isScanning = true;
    const isMultiFace = multiFaceToggle ? multiFaceToggle.checked : false;
    try {
      const { ok: httpOk, status: httpStatus, data } = await SRRL.fetchJson('/attendance/api/recognize', {
        method: 'POST',
        body: JSON.stringify({
          frame: frameDataUrl,
          class_id: Number(classSelect.value),
          section_id: Number(sectionSelect.value),
          date: dateInput.value,
          multi_face: isMultiFace,
        }),
      });

      if (!httpOk && httpStatus === 403) {
        stopAutoLoop();
        drawFaceOverlays([]);
        showFeedback('danger', `<i class="bi bi-shield-exclamation me-1"></i> ${escapeHtml(data.message || 'Unauthorized attendance operation.')}`);
        return;
      }

      if (data.status === 'session_closed') {
        stopAutoLoop();
        if (detectedFacesBadge) detectedFacesBadge.classList.add('d-none');
        drawFaceOverlays([]);
        showFeedback('warning', escapeHtml(data.message));
        return;
      }

      if (data.multi_face) {
        const faceCount = data.face_count || 0;
        if (detectedFacesBadge) {
          detectedFacesBadge.classList.remove('d-none');
          detectedFacesBadge.textContent = `${faceCount} face${faceCount === 1 ? '' : 's'}`;
        }
        drawFaceOverlays(data.results || []);

        if (faceCount === 0) {
          showFeedback('secondary', escapeHtml(data.message || 'Scanning for faces...'));
          return;
        }

        let queueUpdated = false;
        (data.results || []).forEach((item) => {
          if ((item.status === 'marked' || item.status === 'already_marked' || item.status === 'already_checked_out') && item.student_pk) {
            if (pendingQueue.delete(item.student_pk)) queueUpdated = true;
          } else if (item.status === 'needs_verification' && item.student_pk) {
            pendingQueue.set(item.student_pk, item);
            queueUpdated = true;
          }
        });
        if (queueUpdated) renderPendingQueue();

        const alreadyList = Array.isArray(data.already_checked_in_students) ? data.already_checked_in_students : [];
        const alreadyCardsHtml = alreadyList.map((st) => `
          <div class="d-flex flex-wrap justify-content-between align-items-center gap-2 border rounded p-2 mt-2 bg-white text-dark">
            <div class="small">
              <div class="fw-bold"><i class="bi bi-info-circle-fill text-warning me-1"></i> Attendance Already Marked &mdash; This student has already checked in today.</div>
              <div>
                <strong>${escapeHtml(st.student_name)}</strong> (<code>${escapeHtml(st.student_id)}</code>) &bull;
                Check-In: <strong>${escapeHtml(st.check_in_time)}</strong> &bull;
                Status: <strong>${escapeHtml(st.attendance_status)}</strong>
              </div>
            </div>
            ${st.can_checkout ? `<button type="button" class="btn btn-primary btn-sm feedback-checkout-btn" data-pk="${st.student_pk}"><i class="bi bi-box-arrow-right me-1"></i> Check-Out</button>` : ''}
          </div>`).join('');

        if (data.marked_count > 0) {
          const namesHtml = (data.marked_students || []).map((n) => escapeHtml(n)).join(', ');
          showFeedback(
            'success',
            `<strong>Check-In Successful (${data.marked_count})!</strong> ${namesHtml}<div class="small mt-1">${escapeHtml(data.message)}</div>${alreadyCardsHtml}`
          );
          await loadRoster();
        } else if (alreadyList.length > 0) {
          showFeedback(
            'warning',
            `<div class="fw-semibold">${escapeHtml(data.message)}</div>${alreadyCardsHtml}`
          );
        } else if (data.already_checked_out_count > 0) {
          showFeedback('info', `<i class="bi bi-check2-all me-1"></i> ${escapeHtml(data.message)}`);
        } else if (data.needs_verification_count > 0) {
          showFeedback('warning', `${escapeHtml(data.message)} Confirm students in the verification panel below.`);
        } else {
          showFeedback('secondary', escapeHtml(data.message || 'Faces detected but not recognized.'));
        }
        feedAlert.querySelectorAll('.feedback-checkout-btn').forEach((btn) => {
          btn.addEventListener('click', () => performCheckout(Number(btn.dataset.pk), btn));
        });
        return;
      }

      // Single-face mode
      if (detectedFacesBadge) detectedFacesBadge.classList.add('d-none');
      drawFaceOverlays(data.bbox ? [data] : []);

      if (data.status === 'marked') {
        showFeedback(
          'success',
          `<strong>Check-In Successful!</strong> ${escapeHtml(data.student_name)} (<code>${escapeHtml(data.student_id)}</code>) &mdash; Status: <strong>${escapeHtml(data.attendance_status)}</strong> at ${escapeHtml(data.check_in_time)} (Confidence: ${Math.round((data.confidence || 0) * 100)}%).`
        );
        await loadRoster();
      } else if (data.status === 'already_marked') {
        const checkoutBtn = data.can_checkout
          ? `<button type="button" class="btn btn-primary btn-sm ms-auto" id="feedbackCheckoutBtn"><i class="bi bi-box-arrow-right me-1"></i> Check-Out</button>`
          : '';
        showFeedback(
          'warning',
          `<div class="d-flex flex-wrap align-items-center justify-content-between gap-2">` +
          `<div>` +
          `<div class="fw-bold"><i class="bi bi-exclamation-triangle-fill me-1"></i> Attendance Already Marked &mdash; This student has already checked in today.</div>` +
          `<div class="mt-1 small"><strong>Student:</strong> ${escapeHtml(data.student_name)} (<code>${escapeHtml(data.student_id)}</code>) &bull; ` +
          `<strong>Check-In:</strong> ${escapeHtml(data.check_in_time)} &bull; ` +
          `<strong>Status:</strong> ${escapeHtml(data.attendance_status)}</div>` +
          `</div>${checkoutBtn}</div>`
        );
        const fbBtn = document.getElementById('feedbackCheckoutBtn');
        if (fbBtn && data.student_pk) {
          fbBtn.addEventListener('click', () => performCheckout(Number(data.student_pk), fbBtn));
        }
      } else if (data.status === 'already_checked_out') {
        showFeedback(
          'info',
          `<div class="fw-bold"><i class="bi bi-check2-all me-1"></i> Attendance Session Completed</div>` +
          `<div class="small mt-1"><strong>${escapeHtml(data.student_name)}</strong> (<code>${escapeHtml(data.student_id)}</code>) &bull; ` +
          `Check-In: ${escapeHtml(data.check_in_time)} &bull; Check-Out: ${escapeHtml(data.check_out_time)} &bull; Duration: ${escapeHtml(data.total_duration)}</div>`
        );
      } else if (data.status === 'needs_verification' && verifyModal) {
        stopAutoLoop();
        pendingCandidate = data;
        verifyNameEl.textContent = data.student_name;
        verifyIdEl.textContent = data.student_id;
        verifyConfEl.textContent = `${Math.round((data.confidence || 0) * 100)}%`;
        verifyModal.show();
        showFeedback('warning', escapeHtml(data.message));
      } else {
        showFeedback('secondary', escapeHtml(data.message || 'Scanning...'));
      }
    } finally {
      isScanning = false;
    }
  }

  function captureVideoFrame() {
    if (!stream || !video.videoWidth) return null;
    const canvas = document.createElement('canvas');
    canvas.width = video.videoWidth;
    canvas.height = video.videoHeight;
    canvas.getContext('2d').drawImage(video, 0, 0);
    return canvas.toDataURL('image/jpeg', 0.88);
  }

  function startAutoLoop() {
    stopAutoLoop();
    if (!autoScanToggle.checked || !stream) return;
    autoTimer = setInterval(() => {
      if (currentSessionStatus === 'closed') {
        stopAutoLoop();
        return;
      }
      const frame = captureVideoFrame();
      if (frame) recognizeFrame(frame);
    }, 1800);
  }

  function stopAutoLoop() {
    if (autoTimer) {
      clearInterval(autoTimer);
      autoTimer = null;
    }
  }

  async function startCamera() {
    if (!navigator.mediaDevices || !navigator.mediaDevices.getUserMedia) {
      showFeedback('danger', 'Webcam access is unavailable in this browser. Use manual buttons or upload a snapshot.');
      return;
    }
    try {
      const isMultiFace = multiFaceToggle ? multiFaceToggle.checked : true;
      stream = await navigator.mediaDevices.getUserMedia({
        video: {
          width: { ideal: isMultiFace ? 1280 : 640 },
          height: { ideal: isMultiFace ? 720 : 480 },
          facingMode: 'user',
        },
        audio: false,
      });
      video.srcObject = stream;
      await video.play();
      placeholder.classList.add('d-none');
      startBtn.disabled = true;
      stopBtn.disabled = false;
      scanOnceBtn.disabled = false;
      showFeedback(
        'primary',
        isMultiFace
          ? 'Webcam started in Multi-Face mode. Multiple students can look at the camera together.'
          : 'Webcam started. Students can look directly at the camera for automatic attendance.'
      );
      if (autoScanToggle.checked) startAutoLoop();
    } catch (err) {
      showFeedback('danger', `Camera error: ${err.message}`);
    }
  }

  function stopCamera() {
    stopAutoLoop();
    if (stream) {
      stream.getTracks().forEach((t) => t.stop());
      stream = null;
    }
    video.srcObject = null;
    placeholder.classList.remove('d-none');
    startBtn.disabled = false;
    stopBtn.disabled = true;
    scanOnceBtn.disabled = true;
    if (detectedFacesBadge) detectedFacesBadge.classList.add('d-none');
    if (overlay) overlay.getContext('2d').clearRect(0, 0, overlay.width, overlay.height);
  }

  startBtn.addEventListener('click', startCamera);
  stopBtn.addEventListener('click', stopCamera);
  scanOnceBtn.addEventListener('click', () => {
    const frame = captureVideoFrame();
    if (frame) recognizeFrame(frame);
  });

  autoScanToggle.addEventListener('change', () => {
    if (autoScanToggle.checked && stream) startAutoLoop();
    else stopAutoLoop();
  });

  if (multiFaceToggle) {
    multiFaceToggle.addEventListener('change', () => {
      if (!multiFaceToggle.checked) {
        pendingQueue.clear();
        renderPendingQueue();
        if (detectedFacesBadge) detectedFacesBadge.classList.add('d-none');
      }
      drawFaceOverlays([]);
    });
  }

  if (clearPendingVerifyBtn) {
    clearPendingVerifyBtn.addEventListener('click', () => {
      pendingQueue.clear();
      renderPendingQueue();
    });
  }

  if (fallbackFile) {
    fallbackFile.addEventListener('change', (e) => {
      const f = e.target.files[0];
      if (!f) return;
      const reader = new FileReader();
      reader.onload = () => recognizeFrame(reader.result);
      reader.readAsDataURL(f);
      fallbackFile.value = '';
    });
  }

  if (confirmVerifyBtn) {
    confirmVerifyBtn.addEventListener('click', async () => {
      if (!pendingCandidate) return;
      const chosenStatus = document.querySelector('input[name="verifyStatusRadio"]:checked')?.value || 'Present';
      await markManual(
        pendingCandidate.student_pk,
        chosenStatus,
        'face_manual_verified',
        pendingCandidate.confidence
      );
      pendingCandidate = null;
      verifyModal.hide();
    });
  }

  const resetContextAndLoad = () => {
    pendingQueue.clear();
    renderPendingQueue();
    drawFaceOverlays([]);
    loadRoster();
  };

  classSelect.addEventListener('change', resetContextAndLoad);
  sectionSelect.addEventListener('change', resetContextAndLoad);
  dateInput.addEventListener('change', resetContextAndLoad);

  loadRoster();
});

// Dedicated Face Registration Webcam & Multi-Sample Biometric Enrollment

document.addEventListener('DOMContentLoaded', () => {
  const video = document.getElementById('regVideo');
  const overlay = document.getElementById('regOverlay');
  const placeholder = document.getElementById('regCameraPlaceholder');
  const startCamBtn = document.getElementById('startRegCamBtn');
  const stopCamBtn = document.getElementById('stopRegCamBtn');
  const captureBtn = document.getElementById('captureSampleBtn');
  const enrollBtn = document.getElementById('enrollTemplateBtn');
  const clearBtn = document.getElementById('clearSamplesBtn');
  const fallbackInput = document.getElementById('fallbackImageInput');
  const studentSelect = document.getElementById('faceStudentSelect');
  const consentCheck = document.getElementById('enrollConsentConfirm');
  const statusAlert = document.getElementById('regStatusAlert');
  const samplesGrid = document.getElementById('samplesPreviewGrid');
  const sampleCountBadge = document.getElementById('sampleCountBadge');
  const studentMetaBox = document.getElementById('selectedStudentMeta');

  if (!video) return;

  let mediaStream = null;
  let capturedFrames = [];
  const MAX_SAMPLES = 3;

  function setStatus(type, msg) {
    statusAlert.className = `alert alert-${type} mb-3`;
    statusAlert.textContent = msg;
  }

  function updateSamplesUi() {
    sampleCountBadge.textContent = `${capturedFrames.length} / ${MAX_SAMPLES} Samples`;
    samplesGrid.innerHTML = '';
    capturedFrames.forEach((frame, idx) => {
      const col = document.createElement('div');
      col.className = 'col-4';
      col.innerHTML = `
        <div class="border rounded p-1 bg-light text-center">
          <img src="${frame}" alt="Sample ${idx + 1}" class="img-fluid rounded" style="max-height: 90px; object-fit: cover;">
          <div class="small text-muted mt-1">Sample ${idx + 1}</div>
        </div>`;
      samplesGrid.appendChild(col);
    });
    const selectedOpt = studentSelect.options[studentSelect.selectedIndex];
    const eligible = selectedOpt && selectedOpt.dataset.eligible === '1';
    enrollBtn.disabled = !(capturedFrames.length >= 1 && eligible && consentCheck.checked);
  }

  function refreshStudentInfo() {
    const opt = studentSelect.options[studentSelect.selectedIndex];
    if (!opt || !opt.value) {
      studentMetaBox.innerHTML = '<span class="text-muted">Select a student to verify biometric consent status.</span>';
      updateSamplesUi();
      return;
    }
    const consent = opt.dataset.consent === '1';
    const altOnly = opt.dataset.alt === '1';
    const hasFace = opt.dataset.hasFace === '1';
    const eligible = opt.dataset.eligible === '1';

    let badgeHtml = '';
    if (altOnly) {
      badgeHtml = '<span class="badge badge-soft-secondary">Alternative Manual Attendance Only</span>';
    } else if (!consent) {
      badgeHtml = '<span class="badge badge-soft-danger">Consent Not Recorded</span>';
    } else if (hasFace) {
      badgeHtml = '<span class="badge badge-soft-primary">Face Registered (Admin Update Only)</span>';
    } else {
      badgeHtml = '<span class="badge badge-soft-success">Consented & Ready</span>';
    }

    studentMetaBox.innerHTML = `
      <div class="d-flex flex-wrap justify-content-between align-items-center gap-2">
        <div>
          <strong>${SRRL.escapeHtml(opt.dataset.name)}</strong> <span class="text-muted">(${SRRL.escapeHtml(opt.dataset.code)})</span><br>
          <small class="text-muted">${SRRL.escapeHtml(opt.dataset.classSection)}</small>
        </div>
        <div>${badgeHtml}</div>
      </div>`;

    if (!eligible) {
      setStatus('warning', 'This student cannot enroll a biometric template right now (check consent / alternative attendance / existing template permissions).');
    } else {
      setStatus('info', 'Student verified for biometric enrollment. Start webcam and capture 3 clear frontal samples.');
    }
    updateSamplesUi();
  }

  function drawBbox(bbox, ok) {
    const ctx = overlay.getContext('2d');
    overlay.width = video.videoWidth || 640;
    overlay.height = video.videoHeight || 480;
    ctx.clearRect(0, 0, overlay.width, overlay.height);
    if (!bbox) return;
    const [x, y, w, h] = bbox;
    ctx.strokeStyle = ok ? '#22c55e' : '#f59e0b';
    ctx.lineWidth = 3;
    ctx.strokeRect(x, y, w, h);
  }

  async function startCamera() {
    if (!navigator.mediaDevices || !navigator.mediaDevices.getUserMedia) {
      setStatus('danger', 'Browser webcam API is unavailable. Use HTTPS/localhost or the image upload option below.');
      return;
    }
    try {
      mediaStream = await navigator.mediaDevices.getUserMedia({
        video: { width: { ideal: 640 }, height: { ideal: 480 }, facingMode: 'user' },
        audio: false,
      });
      video.srcObject = mediaStream;
      await video.play();
      placeholder.classList.add('d-none');
      startCamBtn.disabled = true;
      stopCamBtn.disabled = false;
      captureBtn.disabled = false;
      setStatus('primary', 'Webcam active. Look directly at the camera and click "Capture Face Sample".');
    } catch (err) {
      setStatus('danger', `Unable to access webcam: ${err.message}. You may use the image upload fallback below.`);
    }
  }

  function stopCamera() {
    if (mediaStream) {
      mediaStream.getTracks().forEach((t) => t.stop());
      mediaStream = null;
    }
    video.srcObject = null;
    placeholder.classList.remove('d-none');
    startCamBtn.disabled = false;
    stopCamBtn.disabled = true;
    captureBtn.disabled = true;
    const ctx = overlay.getContext('2d');
    ctx.clearRect(0, 0, overlay.width, overlay.height);
  }

  async function validateAndAddFrame(dataUrl) {
    if (capturedFrames.length >= MAX_SAMPLES) {
      setStatus('warning', `Maximum ${MAX_SAMPLES} samples reached. Click "Save Encrypted Template" or clear samples.`);
      return;
    }
    setStatus('info', 'Checking frame for single clear detectable face...');
    const { ok, data } = await SRRL.fetchJson('/face/api/validate-frame', {
      method: 'POST',
      body: JSON.stringify({ frame: dataUrl }),
    });
    if (video.videoWidth) {
      drawBbox(data.bbox, ok && data.ok);
    }
    if (!data.ok) {
      setStatus('warning', data.message || 'Face validation failed.');
      return;
    }
    capturedFrames.push(dataUrl);
    updateSamplesUi();
    setStatus('success', `Sample ${capturedFrames.length} accepted (Quality: ${Math.round((data.quality_score || 0) * 100)}%).`);
  }

  startCamBtn.addEventListener('click', startCamera);
  stopCamBtn.addEventListener('click', stopCamera);

  captureBtn.addEventListener('click', async () => {
    if (!mediaStream || !video.videoWidth) return;
    const canvas = document.createElement('canvas');
    canvas.width = video.videoWidth;
    canvas.height = video.videoHeight;
    canvas.getContext('2d').drawImage(video, 0, 0);
    const dataUrl = canvas.toDataURL('image/jpeg', 0.9);
    await validateAndAddFrame(dataUrl);
  });

  if (fallbackInput) {
    fallbackInput.addEventListener('change', async (e) => {
      const file = e.target.files[0];
      if (!file) return;
      const reader = new FileReader();
      reader.onload = async () => {
        await validateAndAddFrame(reader.result);
      };
      reader.readAsDataURL(file);
      fallbackInput.value = '';
    });
  }

  clearBtn.addEventListener('click', () => {
    capturedFrames = [];
    updateSamplesUi();
    setStatus('info', 'Captured samples cleared.');
  });

  studentSelect.addEventListener('change', refreshStudentInfo);
  consentCheck.addEventListener('change', updateSamplesUi);

  enrollBtn.addEventListener('click', async () => {
    const studentPk = studentSelect.value;
    if (!studentPk || capturedFrames.length === 0) return;
    enrollBtn.disabled = true;
    const origBtnHtml = enrollBtn.innerHTML;
    enrollBtn.innerHTML = '<span class="spinner-border spinner-border-sm me-1"></span> Encrypting &amp; Saving...';
    setStatus('info', 'Generating and encrypting biometric template...');
    try {
      const { ok, data } = await SRRL.fetchJson('/face/api/enroll', {
        method: 'POST',
        body: JSON.stringify({
          student_pk: Number(studentPk),
          frames: capturedFrames,
          consent_confirmed: consentCheck.checked,
        }),
      });
      if (ok && data.ok) {
        setStatus('success', data.message);
        capturedFrames = [];
        const opt = studentSelect.options[studentSelect.selectedIndex];
        if (opt) opt.dataset.hasFace = '1';
        updateSamplesUi();
        refreshStudentInfo();
      } else {
        setStatus('danger', data.message || 'Enrollment failed.');
        updateSamplesUi();
      }
    } catch (err) {
      setStatus('danger', 'Network or server error while saving biometric template.');
      updateSamplesUi();
    } finally {
      enrollBtn.innerHTML = origBtnHtml;
    }
  });

  refreshStudentInfo();
});

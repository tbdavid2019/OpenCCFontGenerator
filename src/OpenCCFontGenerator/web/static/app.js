const STORAGE_KEY = 'opencc_font_jobs_v1';

const MODE_META = {
  convert: {
    heading: '單一字型簡繁轉換與 GSUB 規則編譯',
    subtitle: '上傳來源字型並編譯詞彙級 OpenCC OpenType 查找表（支援備用字型補字、Kobo 與 WOFF2）',
    endpoint: '/api/v1/jobs/convert',
    submitLabel: '送出轉換任務',
  },
  rotate90: {
    heading: '90° 直排字形旋轉工具',
    subtitle: '將漢字與注音符號字形順/逆時針旋轉 90° 並鎖定統一字寬度量',
    endpoint: '/api/v1/jobs/rotate90',
    submitLabel: '送出旋轉任務',
  },
  webfont: {
    heading: 'Webfont WOFF2 與 CSS 樣式表打包',
    subtitle: '將 TTF / OTF 壓縮為 WOFF2 並產生標準 @font-face fonts.css 壓縮包',
    endpoint: '/api/v1/jobs/webfont',
    submitLabel: '開始打包 Webfont',
  },
  'static-family': {
    heading: '靜態多字重字型家族批次建置',
    subtitle: '一次上傳多個字重（或 ZIP 壓縮包），自動配對備用字型字重並輸出完整家族 ZIP',
    endpoint: '/api/v1/jobs/static-family',
    submitLabel: '批次編譯靜態家族',
  },
  'variable-family': {
    heading: '可變字型（Variable Font）實例化家族',
    subtitle: '依 wght 軸切出指定字重靜態實例，結合備用字型補全並編譯 OpenCC 規則',
    endpoint: '/api/v1/jobs/variable-family',
    submitLabel: '實例化並編譯家族',
  },
};

const PHASE_PROGRESS = {
  queued: 12,
  initializing: 25,
  compiling_opencc_font: 68,
  rotating_glyphs_90: 68,
  converting_woff2: 72,
  building_static_family: 68,
  instantiating_variable_family: 68,
  packaging_bundle: 90,
  completed: 100,
  timed_out: 100,
  interrupted: 100,
  failed: 100,
};

const PHASE_LABELS = {
  queued: '排隊等待處理',
  initializing: '啟動獨立轉換環境',
  compiling_opencc_font: '編譯簡繁轉換規則（GSUB）',
  rotating_glyphs_90: '旋轉漢字／注音字形 90°',
  converting_woff2: '壓縮 WOFF2 與產生 CSS',
  building_static_family: '批次編譯靜態多字重家族',
  instantiating_variable_family: '切出可變字型各字重並轉換',
  packaging_bundle: '打包輸出壓縮檔',
  completed: '編譯完成',
  timed_out: '執行逾時中止',
  interrupted: '伺服器重啟中斷',
  failed: '編譯失敗',
};

const MAX_NAME_HEADER_JSON_BYTES = 2 * 1024 * 1024;
const UPLOAD_TIMEOUT_MS = 180000;

const STATUS_LABELS = {
  queued: '排隊中',
  running: '編譯中',
  completed: '已完成',
  failed: '失敗',
  cancelled: '已取消',
};

const state = {
  activeMode: 'convert',
  droppedFiles: new Map(),
  jobIds: loadStoredJobIds(),
  jobs: [],
  initialJobsLoaded: false,
  logOpenState: new Map(),
  jobRenderSig: new Map(),
  jobCardStructSig: new Map(),
  confirmDeleteId: null,
  confirmDeleteTimer: null,
  pollTimer: null,
  pollSeq: 0,
  pollAbort: null,
  pollBackoffMs: 1500,
  elapsedTimer: null,
  previewTimer: null,
  previewSeq: 0,
  previewAbort: null,
  submitting: false,
  activeXhr: null,
  capabilities: null,
};

function quoteShellArg(value) {
  return `'${String(value).replace(/'/g, `'\\''`)}'`;
}

function quoteCurlFileArg(fieldName, filePath) {
  const escaped = String(filePath).replace(/\\/g, '\\\\').replace(/"/g, '\\"');
  return quoteShellArg(`${fieldName}=@"${escaped}"`);
}

function loadStoredJobIds() {
  try {
    const raw = localStorage.getItem(STORAGE_KEY);
    const parsed = raw ? JSON.parse(raw) : [];
    return Array.isArray(parsed) ? parsed.filter((id) => typeof id === 'string') : [];
  } catch {
    return [];
  }
}

function saveStoredJobIds() {
  try {
    localStorage.setItem(STORAGE_KEY, JSON.stringify(state.jobIds.slice(0, 30)));
  } catch {
    // Ignore storage quota errors
  }
}

function formatBytes(bytes) {
  if (!Number.isFinite(bytes) || bytes <= 0) return '0 B';
  if (bytes < 1024) return `${bytes} B`;
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`;
  return `${(bytes / (1024 * 1024)).toFixed(2)} MB`;
}

function formatTTL(seconds) {
  if (seconds === 0) return '0 秒';
  if (!seconds) return '--';
  if (seconds >= 3600) return `${Math.round(seconds / 3600)} 小時`;
  return `${Math.round(seconds / 60)} 分鐘`;
}

function getDropKeyFiles(dropKey, inputEl) {
  if (state.droppedFiles.has(dropKey)) {
    return state.droppedFiles.get(dropKey);
  }
  return inputEl?.files ? Array.from(inputEl.files) : [];
}

function updateDropzoneDisplay(dropzone) {
  const dropKey = dropzone.dataset.drop;
  const input = dropzone.querySelector('input[type="file"]');
  const label = dropzone.querySelector('.dropzone-info p');
  const clearBtn = dropzone.querySelector('[data-clear]');
  const files = getDropKeyFiles(dropKey, input);

  if (!label.dataset.defaultText) {
    label.dataset.defaultText = label.textContent;
  }

  if (files.length === 0) {
    dropzone.classList.remove('has-file');
    label.textContent = label.dataset.defaultText;
    if (clearBtn) clearBtn.hidden = true;
  } else if (files.length === 1) {
    dropzone.classList.add('has-file');
    label.textContent = `已選擇：${files[0].name}（${formatBytes(files[0].size)}）`;
    if (clearBtn) clearBtn.hidden = false;
  } else {
    dropzone.classList.add('has-file');
    const total = files.reduce((acc, f) => acc + f.size, 0);
    label.textContent = `已選擇 ${files.length} 個檔案（合計 ${formatBytes(total)}）：${files.slice(0, 3).map((f) => f.name).join('、')}${files.length > 3 ? '…' : ''}`;
    if (clearBtn) clearBtn.hidden = false;
  }
}

function parseAcceptedExtensions(inputEl) {
  const raw = (inputEl?.accept || '').trim();
  if (!raw) return [];
  return raw.split(',').map((ext) => ext.trim().toLowerCase()).filter(Boolean);
}

function hasAcceptedExtension(file, allowedExts) {
  if (!allowedExts.length) return true;
  const lower = (file?.name || '').toLowerCase();
  return allowedExts.some((ext) => lower.endsWith(ext));
}

function syncFallbackDependentControls() {
  document.querySelectorAll('[data-requires-fallback]').forEach((control) => {
    const dropKey = control.dataset.requiresFallback;
    const dropzone = document.querySelector(`.dropzone[data-drop="${dropKey}"]`);
    const input = dropzone?.querySelector('input[type="file"]');
    const hasFallback = getDropKeyFiles(dropKey, input).length > 0;
    control.disabled = !hasFallback;
  });
  document.querySelectorAll('[data-fallback-hint]').forEach((hint) => {
    const dropKey = hint.dataset.fallbackHint;
    const dropzone = document.querySelector(`.dropzone[data-drop="${dropKey}"]`);
    const input = dropzone?.querySelector('input[type="file"]');
    const hasFallback = getDropKeyFiles(dropKey, input).length > 0;
    hint.hidden = hasFallback;
  });
}

function syncKoboNameWarnings() {
  document.querySelectorAll('[data-kobo-toggle]').forEach((toggle) => {
    const mode = toggle.dataset.koboToggle;
    const warn = document.querySelector(`[data-kobo-name-warn="${mode}"]`);
    if (warn) {
      warn.hidden = !toggle.checked;
    }
  });
}

function syncConfigHints() {
  const form = getActiveForm();
  const configEl = form?.querySelector('[data-preview-config]');
  const hint = document.querySelector(`[data-config-hint="${state.activeMode}"]`);
  if (!configEl || !hint) return;
  const val = configEl.value;
  if (val === 'twp') {
    hint.className = 'field-hint field-hint-warn';
    hint.innerHTML = '注意：<code>twp</code> 會把原本繁體詞（如「文件→檔案」「支持→支援」）一併改寫，且部分字數變化詞可能導致選字游標錯位。若只需正確台灣字形，建議改選 <strong>s2tw</strong>。';
  } else if (val === 's2tw') {
    hint.className = 'field-hint';
    hint.innerHTML = '目前為日常最推薦的 <strong>s2tw</strong>（僅調整字形，不改變詞彙與字數）。';
  } else {
    hint.className = 'field-hint';
    hint.innerHTML = '日常閱讀簡繁混合內容建議選 <strong>s2tw</strong>，避免 <code>twp</code> 誤改正常繁體詞。';
  }
}

function setupDropzones() {
  document.querySelectorAll('.dropzone').forEach((dropzone) => {
    const dropKey = dropzone.dataset.drop;
    const input = dropzone.querySelector('input[type="file"]');
    const clearBtn = dropzone.querySelector('[data-clear]');

    const labelEl = dropzone.querySelector('.dropzone-info p');
    if (labelEl && !labelEl.dataset.defaultText) {
      labelEl.dataset.defaultText = labelEl.textContent;
    }

    // Allow clicking anywhere on the dropzone card body (outside buttons/labels) to pick files
    dropzone.addEventListener('click', (event) => {
      if (event.target.closest('label, button, input')) return;
      input.click();
    });

    input.addEventListener('change', () => {
      state.droppedFiles.delete(dropKey);
      updateDropzoneDisplay(dropzone);
      syncFallbackDependentControls();
      updateCurlPreview();
    });

    dropzone.addEventListener('dragover', (event) => {
      event.preventDefault();
      dropzone.classList.add('is-dragover');
    });

    dropzone.addEventListener('dragleave', (event) => {
      if (event.relatedTarget && dropzone.contains(event.relatedTarget)) return;
      dropzone.classList.remove('is-dragover');
    });

    dropzone.addEventListener('drop', (event) => {
      event.preventDefault();
      dropzone.classList.remove('is-dragover');
      const incoming = Array.from(event.dataTransfer?.files || []);
      if (!incoming.length) return;
      const allowedExts = parseAcceptedExtensions(input);
      const validFiles = incoming.filter((f) => hasAcceptedExtension(f, allowedExts));
      const rejected = incoming.filter((f) => !hasAcceptedExtension(f, allowedExts));
      if (rejected.length) {
        showFeedback(`已忽略不支援的檔案格式：${rejected.map((f) => f.name).join('、')}（僅支援 ${allowedExts.join(' / ')}）。`);
      }
      if (!validFiles.length) return;
      if (!input.multiple && validFiles.length > 1) {
        showFeedback(`此欄位僅支援單一檔案，已選取第一個檔案「${validFiles[0].name}」。`);
      } else if (!rejected.length) {
        hideFeedback();
      }
      state.droppedFiles.set(dropKey, input.multiple ? validFiles : [validFiles[0]]);
      updateDropzoneDisplay(dropzone);
      syncFallbackDependentControls();
      updateCurlPreview();
    });

    if (clearBtn) {
      clearBtn.addEventListener('click', (event) => {
        event.stopPropagation();
        state.droppedFiles.delete(dropKey);
        input.value = '';
        updateDropzoneDisplay(dropzone);
        syncFallbackDependentControls();
        updateCurlPreview();
      });
    }
  });
}

function syncDrawerInert() {
  const rail = document.getElementById('nav-rail');
  const mainCol = document.querySelector('.main-column');
  const isMobile = window.matchMedia('(max-width: 900px)').matches;
  const isOpen = rail.classList.contains('is-open');
  rail.inert = isMobile && !isOpen;
  if (mainCol) {
    mainCol.inert = isMobile && isOpen;
  }
}

function switchMode(mode) {
  state.activeMode = mode;
  document.querySelectorAll('.mode-btn').forEach((btn) => {
    const active = btn.dataset.mode === mode;
    btn.classList.toggle('is-active', active);
    if (active) {
      btn.setAttribute('aria-current', 'page');
    } else {
      btn.removeAttribute('aria-current');
    }
  });

  document.querySelectorAll('.mode-form').forEach((form) => {
    form.hidden = form.dataset.mode !== mode;
  });

  const meta = MODE_META[mode];
  document.getElementById('mode-heading').textContent = meta.heading;
  document.getElementById('mode-subtitle').textContent = meta.subtitle;
  document.getElementById('submit-btn').textContent = meta.submitLabel;

  hideFeedback();
  const drawerWasOpen = document.getElementById('nav-rail').classList.contains('is-open');
  closeMobileDrawer(false);
  if (drawerWasOpen) {
    document.getElementById('mode-heading').focus({ preventScroll: true });
  }
  syncConfigHints();
  syncFallbackDependentControls();
  syncKoboNameWarnings();
  refreshSpecimen();
  updateCurlPreview();
}

function openMobileDrawer() {
  const rail = document.getElementById('nav-rail');
  rail.classList.add('is-open');
  document.getElementById('nav-backdrop').hidden = false;
  document.getElementById('mobile-nav-btn').setAttribute('aria-expanded', 'true');
  syncDrawerInert();
  const focusTarget = rail.querySelector('.mode-btn.is-active') || rail.querySelector('.mode-btn');
  if (focusTarget) {
    focusTarget.focus();
  }
}

function closeMobileDrawer(restoreFocus = false) {
  const rail = document.getElementById('nav-rail');
  const wasOpen = rail.classList.contains('is-open');
  rail.classList.remove('is-open');
  document.getElementById('nav-backdrop').hidden = true;
  const navBtn = document.getElementById('mobile-nav-btn');
  navBtn.setAttribute('aria-expanded', 'false');
  syncDrawerInert();
  if (restoreFocus && wasOpen) {
    navBtn.focus();
  }
}

function getActiveForm() {
  return document.getElementById(`form-${state.activeMode}`);
}

function getActivePreviewParams() {
  const form = getActiveForm();
  const configEl = form?.querySelector('[data-preview-config]');
  const noPuncEl = form?.querySelector('[data-preview-nopunc]');
  return {
    supportsOpenCC: Boolean(configEl),
    config: configEl ? configEl.value : 's2t',
    noPunc: noPuncEl ? noPuncEl.checked : false,
  };
}

function getSpecimenLang(config) {
  if (config === 't2s') return 'zh-Hans';
  if (config === 's2hk') return 'zh-Hant-HK';
  if (config === 'twp' || config === 's2tw') return 'zh-Hant-TW';
  return 'zh-Hant';
}

async function refreshSpecimen() {
  const pairsEl = document.getElementById('specimen-pairs');
  const metaEl = document.getElementById('specimen-meta');
  const customInput = document.getElementById('specimen-custom-input');
  const customOut = document.getElementById('specimen-custom-output');
  const { supportsOpenCC, config, noPunc } = getActivePreviewParams();

  if (state.previewAbort) {
    state.previewAbort.abort();
    state.previewAbort = null;
  }
  const reqSeq = ++state.previewSeq;

  if (!supportsOpenCC) {
    pairsEl.innerHTML = '';
    const notice = document.createElement('div');
    notice.className = 'specimen-pair';
    const desc = state.activeMode === 'rotate90'
      ? '模式說明：保留既有編碼表並將漢字／注音字形旋轉 90°，依字型 unitsPerEm 鎖定等寬正方形框'
      : '模式說明：不修改 OpenType GSUB 轉換表，專注壓縮 WOFF2 並生成 @font-face fonts.css';
    notice.textContent = desc;
    pairsEl.appendChild(notice);
    customInput.parentElement.hidden = true;
    metaEl.textContent = state.activeMode === 'rotate90' ? '模式：90° 直排旋轉' : '模式：Webfont 打包';
    return;
  }

  customInput.parentElement.hidden = false;
  customInput.placeholder = config === 't2s'
    ? '輸入詞彙試轉（例如：軟體「你好」）'
    : '輸入詞彙試轉（例如：软件“你好”）';
  const text = customInput.value.trim();
  const qs = new URLSearchParams({ config, no_punc: String(noPunc) });
  if (text) qs.set('text', text);

  const controller = new AbortController();
  state.previewAbort = controller;

  try {
    const resp = await fetch(`/api/v1/preview?${qs.toString()}`, { signal: controller.signal });
    if (reqSeq !== state.previewSeq) return;
    if (!resp.ok) {
      metaEl.textContent = `預覽暫時無法載入（HTTP ${resp.status}）`;
      return;
    }
    const data = await resp.json();
    if (reqSeq !== state.previewSeq) return;

    const specimenLang = getSpecimenLang(config);
    pairsEl.innerHTML = '';
    for (const item of data.pairs) {
      const pair = document.createElement('div');
      pair.className = 'specimen-pair';
      const src = document.createElement('span');
      src.className = 'specimen-src';
      src.textContent = item.source;
      const arr = document.createElement('span');
      arr.className = 'specimen-arrow';
      arr.textContent = '→';
      const dst = document.createElement('span');
      dst.className = 'specimen-dst';
      dst.setAttribute('lang', specimenLang);
      dst.textContent = item.converted;
      pair.append(src, arr, dst);
      pairsEl.appendChild(pair);
    }

    if (text && data.sample_converted !== null) {
      customOut.setAttribute('lang', specimenLang);
      customOut.textContent = data.sample_converted;
      customOut.hidden = false;
    } else {
      customOut.hidden = true;
      customOut.textContent = '';
    }

    metaEl.textContent = `預覽：${config} · ${noPunc ? '不轉標點' : '轉換標點'} · 詞表試算`;
  } catch (err) {
    if (err?.name !== 'AbortError' && reqSeq === state.previewSeq) {
      metaEl.textContent = '預覽暫時離線';
    }
  }
}

function validateSelectedFilesSize(files) {
  if (!files.length || !state.capabilities) return;
  const maxFileMb = Number(state.capabilities.max_file_mb);
  const maxTotalMb = Number(state.capabilities.max_total_upload_mb);
  if (Number.isFinite(maxFileMb) && maxFileMb > 0) {
    const maxFileBytes = maxFileMb * 1024 * 1024;
    const oversized = files.find((f) => f.size > maxFileBytes);
    if (oversized) {
      throw new Error(`檔案「${oversized.name}」（${formatBytes(oversized.size)}）超過單檔上限 ${maxFileMb} MB。`);
    }
  }
  if (Number.isFinite(maxTotalMb) && maxTotalMb > 0) {
    const maxTotalBytes = maxTotalMb * 1024 * 1024;
    const totalBytes = files.reduce((sum, f) => sum + f.size, 0);
    if (totalBytes > maxTotalBytes) {
      throw new Error(`選取檔案總容量（${formatBytes(totalBytes)}）超過單次上傳上限 ${maxTotalMb} MB。`);
    }
  }
}

function buildFormDataForActiveMode() {
  const mode = state.activeMode;
  const form = getActiveForm();
  const fd = new FormData();

  if (mode === 'convert') {
    const srcFiles = getDropKeyFiles('convert-source', form.querySelector('#convert-source-input'));
    if (!srcFiles.length) throw new Error('請先選擇來源字型檔案。');
    const fbFiles = getDropKeyFiles('convert-fallback', form.querySelector('#convert-fallback-input'));
    const jsonInput = form.querySelector('#convert-name-json');
    const jsonFiles = jsonInput?.files?.length ? [jsonInput.files[0]] : [];
    if (jsonFiles.length && jsonFiles[0].size > MAX_NAME_HEADER_JSON_BYTES) {
      throw new Error(`名稱標頭 JSON 檔「${jsonFiles[0].name}」（${formatBytes(jsonFiles[0].size)}）超過 2 MB 上限。`);
    }
    validateSelectedFilesSize([...srcFiles, ...fbFiles, ...jsonFiles]);

    fd.append('source_font', srcFiles[0]);
    if (fbFiles.length) fd.append('fallback_font', fbFiles[0]);
    if (jsonFiles.length) fd.append('name_header_file', jsonFiles[0]);

    appendFormFields(fd, form, ['source_font', 'fallback_font', 'name_header_file']);
    return fd;
  }

  if (mode === 'rotate90') {
    const srcFiles = getDropKeyFiles('rotate-source', form.querySelector('#rotate-source-input'));
    if (!srcFiles.length) throw new Error('請先選擇要旋轉的來源字型檔。');
    validateSelectedFilesSize(srcFiles);
    fd.append('source_font', srcFiles[0]);
    appendFormFields(fd, form, ['source_font']);
    return fd;
  }

  if (mode === 'webfont') {
    const srcFiles = getDropKeyFiles('webfont-source', form.querySelector('#webfont-source-input'));
    if (!srcFiles.length) throw new Error('請先選擇來源字型檔 (.ttf / .otf)。');
    validateSelectedFilesSize(srcFiles);
    fd.append('source_font', srcFiles[0]);
    appendFormFields(fd, form, ['source_font']);
    return fd;
  }

  if (mode === 'static-family') {
    const srcFiles = getDropKeyFiles('static-sources', form.querySelector('#static-sources-input'));
    if (!srcFiles.length) throw new Error('請至少上傳一個來源靜態字型檔或 ZIP 壓縮包。');
    const fbFiles = getDropKeyFiles('static-fallbacks', form.querySelector('#static-fallbacks-input'));
    validateSelectedFilesSize([...srcFiles, ...fbFiles]);
    srcFiles.forEach((f) => fd.append('source_files', f));
    fbFiles.forEach((f) => fd.append('fallback_files', f));

    appendFormFields(fd, form, ['source_files', 'fallback_files']);
    return fd;
  }

  if (mode === 'variable-family') {
    const srcFiles = getDropKeyFiles('vf-source', form.querySelector('#vf-source-input'));
    if (!srcFiles.length) throw new Error('請選擇來源 Variable Font 主檔。');
    const fbFiles = getDropKeyFiles('vf-fallbacks', form.querySelector('#vf-fallbacks-input'));
    if (!fbFiles.length) throw new Error('可變字型家族模式必須上傳對應字重的備用字型群（多檔或 ZIP）。');
    validateSelectedFilesSize([...srcFiles, ...fbFiles]);
    fd.append('source_font', srcFiles[0]);
    fbFiles.forEach((f) => fd.append('fallback_files', f));

    const checkedWeights = Array.from(form.querySelectorAll('#vf-weights-grid input:checked')).map((el) => el.value);
    if (checkedWeights.length > 0) {
      fd.append('weights', checkedWeights.join(','));
    }

    appendFormFields(fd, form, ['source_font', 'fallback_files']);
    return fd;
  }

  throw new Error('未知的轉換模式。');
}

function appendFormFields(fd, form, skipNames) {
  const skip = new Set(skipNames);
  form.querySelectorAll('input, select').forEach((el) => {
    if (!el.name || el.type === 'hidden' || el.disabled || skip.has(el.name)) return;
    if (el.type === 'checkbox') {
      fd.append(el.name, el.checked ? 'true' : 'false');
    } else if (el.value !== '') {
      fd.append(el.name, el.value);
    }
  });
}

function updateCurlPreview() {
  const mode = state.activeMode;
  const form = getActiveForm();
  const origin = window.location.origin;
  const endpoint = MODE_META[mode].endpoint;
  const parts = [`curl -X POST ${quoteShellArg(`${origin}${endpoint}`)}`];

  if (mode === 'convert') {
    const src = getDropKeyFiles('convert-source', form.querySelector('#convert-source-input'));
    const srcName = src.length ? src[0].name : 'SourceFont.ttf';
    parts.push(`  -F ${quoteCurlFileArg('source_font', `/path/to/${srcName}`)}`);
    const fb = getDropKeyFiles('convert-fallback', form.querySelector('#convert-fallback-input'));
    if (fb.length) parts.push(`  -F ${quoteCurlFileArg('fallback_font', `/path/to/${fb[0].name}`)}`);
    const jsonInput = form.querySelector('#convert-name-json');
    if (jsonInput?.files?.length) {
      parts.push(`  -F ${quoteCurlFileArg('name_header_file', `/path/to/${jsonInput.files[0].name}`)}`);
    }
  } else if (mode === 'rotate90') {
    const src = getDropKeyFiles('rotate-source', form.querySelector('#rotate-source-input'));
    const srcName = src.length ? src[0].name : 'SourceFont.ttf';
    parts.push(`  -F ${quoteCurlFileArg('source_font', `/path/to/${srcName}`)}`);
  } else if (mode === 'webfont') {
    const src = getDropKeyFiles('webfont-source', form.querySelector('#webfont-source-input'));
    const srcName = src.length ? src[0].name : 'SourceFont.ttf';
    parts.push(`  -F ${quoteCurlFileArg('source_font', `/path/to/${srcName}`)}`);
  } else if (mode === 'static-family') {
    const srcs = getDropKeyFiles('static-sources', form.querySelector('#static-sources-input'));
    if (srcs.length) {
      srcs.forEach((f) => parts.push(`  -F ${quoteCurlFileArg('source_files', `/path/to/${f.name}`)}`));
    } else {
      parts.push('  -F \'source_files=@"/path/to/fonts_static.zip"\'');
    }
    const fbs = getDropKeyFiles('static-fallbacks', form.querySelector('#static-fallbacks-input'));
    if (fbs.length) {
      fbs.forEach((f) => parts.push(`  -F ${quoteCurlFileArg('fallback_files', `/path/to/${f.name}`)}`));
    }
  } else if (mode === 'variable-family') {
    const src = getDropKeyFiles('vf-source', form.querySelector('#vf-source-input'));
    const srcName = src.length ? src[0].name : 'VariableFont.ttf';
    parts.push(`  -F ${quoteCurlFileArg('source_font', `/path/to/${srcName}`)}`);
    const fbs = getDropKeyFiles('vf-fallbacks', form.querySelector('#vf-fallbacks-input'));
    if (fbs.length) {
      fbs.forEach((f) => parts.push(`  -F ${quoteCurlFileArg('fallback_files', `/path/to/${f.name}`)}`));
    } else {
      parts.push('  -F \'fallback_files=@"/path/to/NotoSansTC.zip"\'');
    }
    const weights = Array.from(form.querySelectorAll('#vf-weights-grid input:checked')).map((el) => el.value);
    if (weights.length) parts.push(`  --form-string ${quoteShellArg(`weights=${weights.join(',')}`)}`);
  }

  form.querySelectorAll('input, select').forEach((el) => {
    if (!el.name || el.type === 'file' || el.type === 'hidden' || el.disabled) return;
    if (el.type === 'checkbox') {
      if (el.checked) parts.push(`  --form-string ${quoteShellArg(`${el.name}=true`)}`);
    } else if (el.value !== '') {
      parts.push(`  --form-string ${quoteShellArg(`${el.name}=${el.value}`)}`);
    }
  });

  document.getElementById('curl-preview').textContent = parts.join(' \\\n');
}

function showFeedback(message, isOk = false) {
  const el = document.getElementById('form-feedback');
  el.textContent = message;
  el.setAttribute('role', isOk ? 'status' : 'alert');
  el.classList.toggle('is-ok', isOk);
  el.hidden = false;
  el.scrollIntoView({ behavior: 'smooth', block: 'nearest' });
}

function hideFeedback() {
  const el = document.getElementById('form-feedback');
  el.hidden = true;
  el.textContent = '';
}

function setSubmitting(submitting, progressPct = 0) {
  state.submitting = submitting;
  const btn = document.getElementById('submit-btn');
  const wrap = document.getElementById('upload-progress-wrap');
  const text = document.getElementById('upload-progress-text');
  const fill = document.getElementById('upload-progress-fill');
  const bar = document.getElementById('upload-progressbar');
  const hint = document.getElementById('submit-hint');

  btn.disabled = submitting;
  wrap.hidden = !submitting;
  hint.hidden = submitting;
  text.textContent = progressPct >= 100
    ? '上傳完成，伺服器驗證與解壓中…'
    : `上傳至伺服器中 ${progressPct}%`;
  fill.style.width = `${progressPct}%`;
  if (bar) {
    bar.setAttribute('aria-valuenow', String(progressPct));
  }
}

function submitActiveJob() {
  if (state.submitting) return;
  hideFeedback();

  const activeForm = getActiveForm();
  if (activeForm && !activeForm.reportValidity()) {
    return;
  }

  let formData;
  try {
    formData = buildFormDataForActiveMode();
  } catch (err) {
    showFeedback(err.message);
    return;
  }

  const endpoint = MODE_META[state.activeMode].endpoint;
  const xhr = new XMLHttpRequest();
  xhr.open('POST', endpoint, true);
  xhr.timeout = UPLOAD_TIMEOUT_MS;
  state.activeXhr = xhr;

  setSubmitting(true, 0);

  xhr.upload.onprogress = (event) => {
    if (!event.lengthComputable) return;
    const pct = Math.min(100, Math.round((event.loaded / event.total) * 100));
    setSubmitting(true, pct);
  };

  xhr.onload = () => {
    state.activeXhr = null;
    setSubmitting(false);
    let payload = null;
    try {
      payload = JSON.parse(xhr.responseText);
    } catch {
      payload = null;
    }

    if (xhr.status >= 200 && xhr.status < 300 && payload?.job_id) {
      state.jobIds = [payload.job_id, ...state.jobIds.filter((id) => id !== payload.job_id)].slice(0, 30);
      saveStoredJobIds();
      upsertJobRecord(payload);
      renderJobs();
      schedulePolling(1500, true);
      showFeedback(`已建立任務 ${payload.job_id}，背景編譯開始。`, true);
      refreshStatusBanner();
    } else {
      const detail = payload?.detail || `提交失敗（HTTP ${xhr.status}）`;
      showFeedback(typeof detail === 'string' ? detail : '參數格式驗證失敗，請確認輸入欄位後再試。');
    }
  };

  xhr.onerror = () => {
    state.activeXhr = null;
    setSubmitting(false);
    showFeedback('網路連線異常，無法上傳至伺服器。');
  };

  xhr.onabort = () => {
    state.activeXhr = null;
    setSubmitting(false);
    showFeedback('已取消檔案上傳。');
  };

  xhr.ontimeout = () => {
    state.activeXhr = null;
    setSubmitting(false);
    showFeedback('上傳逾時，請確認網路連線或減少單次檔案大小後再試。');
  };

  xhr.send(formData);
}

function upsertJobRecord(job) {
  const idx = state.jobs.findIndex((item) => item.job_id === job.job_id);
  if (idx >= 0) {
    state.jobs[idx] = job;
  } else {
    state.jobs.unshift(job);
  }
}

async function fetchStoredJobs() {
  if (!state.jobIds.length) {
    if (state.pollAbort) {
      state.pollAbort.abort();
      state.pollAbort = null;
    }
    state.jobs = [];
    state.initialJobsLoaded = true;
    state.pollBackoffMs = 1500;
    renderJobs();
    return;
  }

  if (state.pollAbort) {
    state.pollAbort.abort();
    state.pollAbort = null;
  }
  const controller = new AbortController();
  state.pollAbort = controller;
  const reqSeq = ++state.pollSeq;

  const shouldKeepPolling = state.jobs.some((j) => j.status === 'queued' || j.status === 'running') || !state.jobs.length;
  const queriedIds = [...state.jobIds];
  const queriedSet = new Set(queriedIds);
  try {
    const qs = new URLSearchParams({ ids: queriedIds.join(',') });
    const resp = await fetch(`/api/v1/jobs?${qs.toString()}`, { signal: controller.signal });
    if (reqSeq !== state.pollSeq) return;
    if (!resp.ok) {
      state.pollBackoffMs = Math.min(10000, state.pollBackoffMs * 2);
      if (shouldKeepPolling || state.jobs.some((j) => j.status === 'queued' || j.status === 'running')) {
        schedulePolling(state.pollBackoffMs);
      }
      return;
    }
    const data = await resp.json();
    if (reqSeq !== state.pollSeq) return;
    state.pollBackoffMs = 1500;
    const byId = new Map(data.map((j) => [j.job_id, j]));
    const existingById = new Map(state.jobs.map((j) => [j.job_id, j]));
    // Keep user's submission order while pruning only expired IDs that were part of this query
    const validIds = state.jobIds.filter((id) => byId.has(id) || !queriedSet.has(id));
    if (validIds.length !== state.jobIds.length) {
      state.jobIds = validIds;
      saveStoredJobIds();
    }
    state.jobs = validIds.map((id) => byId.get(id) || existingById.get(id)).filter(Boolean);
    state.initialJobsLoaded = true;
    renderJobs();
    syncElapsedTicker();
    if (state.jobs.some((j) => j.status === 'queued' || j.status === 'running')) {
      schedulePolling(state.pollBackoffMs);
    }
  } catch (err) {
    if (err?.name === 'AbortError' || reqSeq !== state.pollSeq) return;
    state.pollBackoffMs = Math.min(10000, state.pollBackoffMs * 2);
    if (shouldKeepPolling || state.jobs.some((j) => j.status === 'queued' || j.status === 'running')) {
      schedulePolling(state.pollBackoffMs);
    }
  } finally {
    if (state.pollAbort === controller) {
      state.pollAbort = null;
    }
  }
}

function schedulePolling(delayMs = 1500, force = false) {
  if (state.pollTimer && !force) return;
  if (state.pollTimer && force) {
    clearTimeout(state.pollTimer);
    state.pollTimer = null;
  }
  if (force) {
    state.pollBackoffMs = 1500;
  }
  state.pollTimer = setTimeout(async () => {
    state.pollTimer = null;
    await fetchStoredJobs();
    await refreshStatusBanner();
  }, delayMs);
}

function formatJobElapsed(job) {
  if (job.status === 'running' && job.started_at) {
    const startMs = Date.parse(job.started_at);
    if (Number.isFinite(startMs)) {
      const secs = Math.max(0, (Date.now() - startMs) / 1000);
      return `${secs.toFixed(0)}s`;
    }
  }
  return job.elapsed_seconds !== null ? `${job.elapsed_seconds.toFixed(1)}s` : '等待中';
}

function syncElapsedTicker() {
  const hasRunning = state.jobs.some((j) => j.status === 'running');
  if (hasRunning && !state.elapsedTimer) {
    state.elapsedTimer = setInterval(() => {
      if (document.hidden) return;
      state.jobs.forEach((job) => {
        if (job.status !== 'running') return;
        const card = document.querySelector(`.job-card[data-job-id="${job.job_id}"]`);
        const elapsedSpan = card?.querySelector('.job-elapsed');
        if (elapsedSpan) {
          elapsedSpan.textContent = formatJobElapsed(job);
        }
      });
    }, 1000);
  } else if (!hasRunning && state.elapsedTimer) {
    clearInterval(state.elapsedTimer);
    state.elapsedTimer = null;
  }
}

function buildJobTags(job) {
  const s = job.summary || {};
  const tags = [];
  if (s.config) tags.push(s.config);
  if (s.no_punc === true) tags.push('no_punc');
  if (s.force_vertical === true) tags.push('vert');
  if (s.direction) tags.push(s.direction);
  if (s.kobo_mode === true) tags.push('kobo');
  if (s.output_woff2 === true) tags.push('woff2');
  if (Array.isArray(s.weights) && s.weights.length) tags.push(`${s.weights.length} 字重`);
  return tags;
}

function describeJobTitle(job) {
  const s = job.summary || {};
  if (s.source_filename) return `${s.source_filename}`;
  if (s.source_count) return `靜態家族批次（${s.source_count} 個來源字型）`;
  return `任務 (${job.mode})`;
}

function getCardStructureSig(job) {
  return JSON.stringify({
    status: job.status,
    error: job.error || '',
    hasLog: Boolean(job.log_tail && job.log_tail.length > 0),
    downloadUrl: job.download_url || '',
    artifacts: (job.artifacts || []).map((a) => `${a.filename}:${a.size_bytes}:${a.primary}`),
  });
}

function formatStatusLabel(job) {
  return job.status === 'queued' && job.queue_position > 0
    ? `排隊 #${job.queue_position}`
    : (STATUS_LABELS[job.status] || job.status);
}

function buildJobCard(job) {
  const card = document.createElement('article');
  card.className = 'job-card';
  card.dataset.jobId = job.job_id;

  const head = document.createElement('div');
  head.className = 'job-head';

  const titleWrap = document.createElement('div');
  const title = document.createElement('div');
  title.className = 'job-title';
  title.textContent = describeJobTitle(job);
  const idLine = document.createElement('div');
  idLine.className = 'job-id';
  idLine.textContent = `${job.job_id.slice(0, 12)} · ${job.mode}`;
  titleWrap.append(title, idLine);

  const jobTags = buildJobTags(job);
  if (jobTags.length) {
    const tagRow = document.createElement('div');
    tagRow.className = 'job-tags';
    jobTags.forEach((label) => {
      const span = document.createElement('span');
      span.className = 'job-tag';
      span.textContent = label;
      tagRow.appendChild(span);
    });
    titleWrap.appendChild(tagRow);
  }

  const statusBadge = document.createElement('span');
  statusBadge.className = `job-status is-${job.status}`;
  statusBadge.textContent = formatStatusLabel(job);

  head.append(titleWrap, statusBadge);

  const line = document.createElement('div');
  line.className = `job-line is-${job.status}`;
  line.setAttribute('role', 'progressbar');
  line.setAttribute('aria-label', `${describeJobTitle(job)} 進度`);
  line.setAttribute('aria-valuemin', '0');
  line.setAttribute('aria-valuemax', '100');
  const progressPct = job.status === 'running'
    ? (PHASE_PROGRESS[job.phase] || 55)
    : (job.status === 'queued' ? 12 : 100);
  line.setAttribute('aria-valuenow', String(progressPct));
  const lineFill = document.createElement('div');
  lineFill.className = 'job-line-fill';
  if (job.status === 'running') {
    lineFill.style.width = `${progressPct}%`;
  }
  line.appendChild(lineFill);

  const metaRow = document.createElement('div');
  metaRow.className = 'job-meta-row';
  const phaseSpan = document.createElement('span');
  phaseSpan.className = 'job-phase';
  phaseSpan.textContent = PHASE_LABELS[job.phase] || job.phase;
  const elapsedSpan = document.createElement('span');
  elapsedSpan.className = 'job-elapsed';
  elapsedSpan.textContent = formatJobElapsed(job);
  metaRow.append(phaseSpan, elapsedSpan);

  card.append(head, line, metaRow);

  if (job.error) {
    const errBox = document.createElement('div');
    errBox.className = 'job-error';
    errBox.textContent = job.error;
    card.appendChild(errBox);
  }

  if (job.log_tail && job.log_tail.length > 0) {
    const details = document.createElement('details');
    details.className = 'job-log-details';
    const defaultOpen = job.status === 'running' || job.status === 'failed';
    details.open = state.logOpenState.has(job.job_id)
      ? state.logOpenState.get(job.job_id)
      : defaultOpen;
    const summary = document.createElement('summary');
    summary.className = 'job-log-summary';
    summary.textContent = `編譯日誌 (${job.log_tail.length} 行)`;
    details.addEventListener('toggle', () => {
      state.logOpenState.set(job.job_id, details.open);
    });
    const pre = document.createElement('pre');
    pre.className = 'job-log';
    pre.textContent = job.log_tail.join('\n');
    details.append(summary, pre);
    card.appendChild(details);
  }

  const actions = document.createElement('div');
  actions.className = 'job-actions';

  if (job.status === 'completed' && job.download_url) {
    const primaryArt = job.artifacts.find((a) => a.primary) || job.artifacts[0];
    const dlBtn = document.createElement('a');
    dlBtn.className = 'btn-download';
    dlBtn.href = job.download_url;
    dlBtn.textContent = `下載主要檔案 (${formatBytes(primaryArt?.size_bytes || 0)})`;
    actions.appendChild(dlBtn);

    for (const art of job.artifacts) {
      if (art.primary) continue;
      const extra = document.createElement('a');
      extra.className = 'btn-artifact';
      extra.href = art.download_url;
      extra.textContent = `${art.filename} (${formatBytes(art.size_bytes)})`;
      actions.appendChild(extra);
    }
  }

  const delBtn = document.createElement('button');
  delBtn.type = 'button';
  const isActive = job.status === 'running' || job.status === 'queued';
  const isConfirming = state.confirmDeleteId === job.job_id;
  delBtn.className = isConfirming ? 'btn-delete-job is-confirming' : 'btn-delete-job';
  delBtn.textContent = isConfirming
    ? (isActive ? '確定中止？' : '確定刪除伺服器檔？')
    : (isActive ? '中止任務' : '刪除檔案');
  delBtn.addEventListener('click', () => requestRemoveJob(job.job_id, isActive));
  actions.appendChild(delBtn);

  card.appendChild(actions);
  return card;
}

function updateJobCardInPlace(card, job) {
  const statusBadge = card.querySelector('.job-status');
  if (statusBadge) {
    statusBadge.className = `job-status is-${job.status}`;
    statusBadge.textContent = formatStatusLabel(job);
  }

  const line = card.querySelector('.job-line');
  const lineFill = card.querySelector('.job-line-fill');
  if (line && lineFill) {
    line.className = `job-line is-${job.status}`;
    const pct = job.status === 'running'
      ? (PHASE_PROGRESS[job.phase] || 55)
      : (job.status === 'queued' ? 12 : 100);
    line.setAttribute('aria-valuenow', String(pct));
    lineFill.style.width = job.status === 'running' ? `${pct}%` : '';
  }

  const phaseSpan = card.querySelector('.job-phase');
  if (phaseSpan) {
    phaseSpan.textContent = PHASE_LABELS[job.phase] || job.phase;
  }

  const elapsedSpan = card.querySelector('.job-elapsed');
  if (elapsedSpan) {
    elapsedSpan.textContent = formatJobElapsed(job);
  }

  if (job.log_tail && job.log_tail.length > 0) {
    const summary = card.querySelector('.job-log-summary');
    const pre = card.querySelector('.job-log');
    if (summary) {
      summary.textContent = `編譯日誌 (${job.log_tail.length} 行)`;
    }
    if (pre) {
      const nextLog = job.log_tail.join('\n');
      if (pre.textContent !== nextLog) {
        const wasAtBottom = pre.scrollTop + pre.clientHeight >= pre.scrollHeight - 8;
        const prevScrollTop = pre.scrollTop;
        pre.textContent = nextLog;
        pre.scrollTop = wasAtBottom ? pre.scrollHeight : prevScrollTop;
      }
    }
  }
}

function renderJobs() {
  const listEl = document.getElementById('job-list');
  const emptyEl = document.getElementById('queue-empty');
  emptyEl.hidden = state.jobs.length > 0;

  if (state.jobs.length === 0) {
    listEl.innerHTML = '';
    state.jobRenderSig.clear();
    state.jobCardStructSig.clear();
    state.logOpenState.clear();
    return;
  }

  const activeIdSet = new Set(state.jobs.map((j) => j.job_id));
  const existingCards = new Map();
  Array.from(listEl.children).forEach((child) => {
    const id = child.dataset?.jobId;
    if (!id || !activeIdSet.has(id)) {
      child.remove();
    } else {
      existingCards.set(id, child);
    }
  });
  for (const id of state.jobRenderSig.keys()) {
    if (!activeIdSet.has(id)) {
      state.jobRenderSig.delete(id);
      state.jobCardStructSig.delete(id);
      state.logOpenState.delete(id);
    }
  }

  state.jobs.forEach((job, index) => {
    const sig = JSON.stringify(job);
    const structSig = getCardStructureSig(job);
    const prevCard = existingCards.get(job.job_id);

    if (prevCard && state.jobRenderSig.get(job.job_id) === sig) {
      const currentAtIndex = listEl.children[index];
      if (currentAtIndex !== prevCard) {
        listEl.insertBefore(prevCard, currentAtIndex || null);
      }
      return;
    }

    if (prevCard && state.jobCardStructSig.get(job.job_id) === structSig) {
      updateJobCardInPlace(prevCard, job);
      const currentAtIndex = listEl.children[index];
      if (currentAtIndex !== prevCard) {
        listEl.insertBefore(prevCard, currentAtIndex || null);
      }
      state.jobRenderSig.set(job.job_id, sig);
      return;
    }

    const prevPre = prevCard?.querySelector('.job-log');
    const hadPrevPre = Boolean(prevPre);
    const prevScrollTop = prevPre ? prevPre.scrollTop : 0;
    const wasAtBottom = prevPre
      ? (prevPre.scrollTop + prevPre.clientHeight >= prevPre.scrollHeight - 8)
      : false;

    const newCard = buildJobCard(job);
    if (prevCard) {
      prevCard.replaceWith(newCard);
      const currentAtIndex = listEl.children[index];
      if (currentAtIndex !== newCard) {
        listEl.insertBefore(newCard, currentAtIndex || null);
      }
    } else {
      const currentAtIndex = listEl.children[index];
      listEl.insertBefore(newCard, currentAtIndex || null);
    }

    state.jobRenderSig.set(job.job_id, sig);
    state.jobCardStructSig.set(job.job_id, structSig);

    const newPre = newCard.querySelector('.job-log');
    if (newPre) {
      if (wasAtBottom || (!hadPrevPre && job.status === 'running')) {
        newPre.scrollTop = newPre.scrollHeight;
      } else {
        newPre.scrollTop = prevScrollTop;
      }
    }
  });
}

function requestRemoveJob(jobId, isActive) {
  if (state.confirmDeleteId !== jobId) {
    state.confirmDeleteId = jobId;
    if (state.confirmDeleteTimer) clearTimeout(state.confirmDeleteTimer);
    renderJobs();
    state.confirmDeleteTimer = setTimeout(() => {
      state.confirmDeleteId = null;
      state.confirmDeleteTimer = null;
      renderJobs();
    }, 4000);
    return;
  }
  state.confirmDeleteId = null;
  if (state.confirmDeleteTimer) {
    clearTimeout(state.confirmDeleteTimer);
    state.confirmDeleteTimer = null;
  }
  removeJob(jobId, isActive);
}

async function removeJob(jobId, _isActive = false) {
  try {
    const resp = await fetch(`/api/v1/jobs/${jobId}`, { method: 'DELETE' });
    if (!(resp.ok || resp.status === 404)) {
      showFeedback(`無法中止或刪除任務 ${jobId}（HTTP ${resp.status}），請稍後再試。`);
      return;
    }
  } catch {
    showFeedback(`網路連線異常，未能確認伺服器是否已中止任務 ${jobId}，請稍後再試。`);
    return;
  }
  state.jobIds = state.jobIds.filter((id) => id !== jobId);
  state.jobs = state.jobs.filter((j) => j.job_id !== jobId);
  state.logOpenState.delete(jobId);
  state.jobRenderSig.delete(jobId);
  state.jobCardStructSig.delete(jobId);
  saveStoredJobIds();
  renderJobs();
  syncElapsedTicker();
  refreshStatusBanner();
}

async function refreshStatusBanner() {
  try {
    const [capResp, healthResp] = await Promise.all([
      fetch('/api/v1/capabilities'),
      fetch('/healthz'),
    ]);
    if (capResp.ok) {
      const cap = await capResp.json();
      state.capabilities = cap;
      document.getElementById('brand-version').textContent =
        `OpenCC ${cap.opencc_data_version || '1.4.2'} · GSUB`;
      document.getElementById('cap-max-file').textContent = `${cap.max_file_mb} MB`;
      document.getElementById('cap-max-total').textContent = `${cap.max_total_upload_mb} MB`;
      document.getElementById('cap-workers').textContent = `${cap.running_jobs}/${cap.max_concurrent_jobs} 運行中`;
      document.getElementById('cap-rate').textContent =
        cap.rate_limit_per_min > 0 ? `${cap.rate_limit_per_min} 次/分` : '無限制';
      document.getElementById('cap-ttl').textContent = formatTTL(cap.job_ttl_seconds);
    }

    if (healthResp.ok || healthResp.status === 503) {
      const health = await healthResp.json();
      const pill = document.getElementById('health-pill');
      pill.classList.remove('is-ok', 'is-busy', 'is-err');
      if (health.status !== 'ok') {
        pill.classList.add('is-err');
        pill.textContent = '服務環境異常';
      } else if (health.running_jobs > 0 || health.queued_jobs > 0) {
        pill.classList.add('is-busy');
        pill.textContent = `運行 ${health.running_jobs} · 排隊 ${health.queued_jobs}`;
      } else {
        pill.classList.add('is-ok');
        pill.textContent = '服務就緒';
      }
    }
  } catch {
    const pill = document.getElementById('health-pill');
    pill.classList.remove('is-ok', 'is-busy');
    pill.classList.add('is-err');
    pill.textContent = '無法連線伺服器';
  }
}

function init() {
  setupDropzones();

  document.querySelectorAll('.mode-btn').forEach((btn) => {
    btn.addEventListener('click', () => switchMode(btn.dataset.mode));
  });

  document.getElementById('mobile-nav-btn').addEventListener('click', openMobileDrawer);
  document.getElementById('nav-backdrop').addEventListener('click', () => closeMobileDrawer(true));
  document.addEventListener('keydown', (event) => {
    if (event.key === 'Escape') {
      closeMobileDrawer(true);
    }
  });
  window.addEventListener('resize', syncDrawerInert);

  document.querySelectorAll('[data-preview-config], [data-preview-nopunc]').forEach((el) => {
    el.addEventListener('change', () => {
      syncConfigHints();
      refreshSpecimen();
      updateCurlPreview();
    });
  });

  document.querySelectorAll('[data-kobo-toggle]').forEach((el) => {
    el.addEventListener('change', syncKoboNameWarnings);
  });

  const nameJsonInput = document.getElementById('convert-name-json');
  const clearNameJsonBtn = document.getElementById('clear-name-json-btn');
  if (nameJsonInput && clearNameJsonBtn) {
    nameJsonInput.addEventListener('change', () => {
      clearNameJsonBtn.hidden = !nameJsonInput.files?.length;
      updateCurlPreview();
    });
    clearNameJsonBtn.addEventListener('click', () => {
      nameJsonInput.value = '';
      clearNameJsonBtn.hidden = true;
      updateCurlPreview();
    });
  }

  document.querySelectorAll('[data-weight-preset]').forEach((btn) => {
    btn.addEventListener('click', () => {
      const preset = btn.dataset.weightPreset;
      document.querySelectorAll('#vf-weights-grid input[type="checkbox"]').forEach((box) => {
        if (preset === 'all') box.checked = true;
        else if (preset === 'none') box.checked = false;
        else if (preset === 'common') box.checked = box.value === 'Regular' || box.value === 'Bold';
      });
      updateCurlPreview();
    });
  });

  document.querySelectorAll('.mode-form').forEach((form) => {
    form.addEventListener('submit', (event) => {
      event.preventDefault();
      submitActiveJob();
    });
    form.addEventListener('keydown', (event) => {
      if ((event.metaKey || event.ctrlKey) && event.key === 'Enter') {
        event.preventDefault();
        submitActiveJob();
      }
    });
  });

  document.querySelectorAll('.mode-form input, .mode-form select').forEach((el) => {
    el.addEventListener('input', updateCurlPreview);
    el.addEventListener('change', updateCurlPreview);
  });

  document.getElementById('specimen-custom-input').addEventListener('input', () => {
    clearTimeout(state.previewTimer);
    state.previewTimer = setTimeout(() => {
      state.previewTimer = null;
      refreshSpecimen();
    }, 180);
  });

  document.getElementById('submit-btn').addEventListener('click', submitActiveJob);

  const cancelUploadBtn = document.getElementById('cancel-upload-btn');
  if (cancelUploadBtn) {
    cancelUploadBtn.addEventListener('click', () => {
      if (state.activeXhr) {
        state.activeXhr.abort();
      }
    });
  }

  window.addEventListener('beforeunload', (event) => {
    if (state.submitting) {
      event.preventDefault();
      event.returnValue = '';
    }
  });

  document.getElementById('copy-curl-btn').addEventListener('click', async () => {
    const preEl = document.getElementById('curl-preview');
    const text = preEl.textContent;
    const btn = document.getElementById('copy-curl-btn');
    try {
      await navigator.clipboard.writeText(text);
      btn.textContent = '已複製';
      setTimeout(() => { btn.textContent = '複製 cURL'; }, 1500);
    } catch {
      const range = document.createRange();
      range.selectNodeContents(preEl);
      const sel = window.getSelection();
      sel?.removeAllRanges();
      sel?.addRange(range);
      btn.textContent = '已選取，請按 Ctrl+C';
      setTimeout(() => { btn.textContent = '複製 cURL'; }, 2500);
    }
  });

  document.getElementById('clear-history-btn').addEventListener('click', () => {
    const loadedIds = new Set(state.jobs.map((j) => j.job_id));
    const activeOnly = state.jobs.filter((j) => j.status === 'queued' || j.status === 'running');
    // Retain IDs not yet loaded into state.jobs so clicking before initial fetch never wipes active jobs
    const unloadedIds = state.initialJobsLoaded ? [] : state.jobIds.filter((id) => !loadedIds.has(id));
    const keepIds = new Set([...activeOnly.map((j) => j.job_id), ...unloadedIds]);
    for (const id of state.logOpenState.keys()) {
      if (!keepIds.has(id)) state.logOpenState.delete(id);
    }
    for (const id of state.jobRenderSig.keys()) {
      if (!keepIds.has(id)) state.jobRenderSig.delete(id);
    }
    for (const id of state.jobCardStructSig.keys()) {
      if (!keepIds.has(id)) state.jobCardStructSig.delete(id);
    }
    state.jobIds = state.jobIds.filter((id) => keepIds.has(id));
    state.jobs = activeOnly;
    saveStoredJobIds();
    renderJobs();
    syncElapsedTicker();
  });

  switchMode('convert');
  refreshStatusBanner();
  fetchStoredJobs();
  setInterval(() => {
    if (!document.hidden) {
      refreshStatusBanner();
    }
  }, 15000);
}

init();

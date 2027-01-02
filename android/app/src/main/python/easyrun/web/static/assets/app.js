import {
  FALLBACK_LIMITS,
  ROUTE_LABELS,
  derivePace,
  durationForPace,
  evaluateRequirements,
  formatDuration,
  lngLatToMapPixel,
  mapPixelToLngLat,
  projectRoute,
  round,
  snapDuration,
  snapIntegerToStep,
  withCustomDistance,
  withCustomDuration,
  withCustomPace,
  withDistance,
  withDuration,
  withIntegerSetting,
  withPace,
} from './core.js';

const $ = (id) => document.getElementById(id);
const SVG_NS = 'http://www.w3.org/2000/svg';
const EMPTY_IMAGE_SRC = 'data:image/gif;base64,R0lGODlhAQABAIAAAAAAAP///ywAAAAAAQABAAACAUwAOw==';
const LOG_TAG_LABELS = {
  BOOT: '启动', AUTH: '登录', DEV: '设备', PLAN: '路线', RUN: '开始', SPLIT: '轨迹',
  FACE: '人脸', DONE: '完成', UNQUALIFIED: '未合格', FAIL: '失败', WARN: '注意',
  ROUTE: '路线', REPLAY: '复现', SCHED: '定时', NET: '网络', BATCH: '批量',
};
const LOG_NETWORK_STORAGE_KEY = 'easyrun.showNetworkLogs';
const clone = (value) => JSON.parse(JSON.stringify(value));
const esc = (value) => String(value ?? '').replace(/[&<>"']/g, (ch) => (
  { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[ch]
));

class ApiError extends Error {
  constructor(message, code = 'error', status = 0) {
    super(message);
    this.code = code;
    this.status = status;
  }
}

const state = {
  config: null,
  limits: clone(FALLBACK_LIMITS),
  draft: null,
  plan: null,
  task: null,
  job: null,
  logs: [],
  nextLogIndex: 0,
  logExpanded: false,
  showNetworkLogs: false,
  planStatus: 'loading',
  planError: '',
  planErrorCode: '',
  online: true,
  pendingSaves: 0,
  saveHadError: false,
  saveError: '',
  planTimer: null,
  planSequence: 0,
  wantTaskRefresh: false,
  busy: false,
  pollTimer: null,
  routeProjection: null,
  renderedPlanId: null,
  schools: [],
  schoolsLoaded: false,
  schoolsLoading: false,
  schoolError: '',
  forcePasswordEntry: false,
  check: null,
  historyRecords: [],
  historyStats: null,
  selectedHistory: new Set(),
  schedulerStatus: null,
  scheduleSaving: false,
  scheduleRunningNow: false,
  scheduleHistoryLoading: false,
  scheduleHistorySelected: new Set(),
  accounts: [],
  batch: null,
  batchActionBusy: false,
  accountFaceEnrolling: '',
  faceItems: [],
  faceCount: 0,
  faceUsableCount: 0,
  faceEnrollmentStale: false,
  faceLimit: 20,
  faceMinBytes: 10 * 1024,
  faceMaxBytes: 250_000,
  faceSourceMaxBytes: 8 * 1024 * 1024,
  faceLoading: false,
  faceUploading: false,
  faceOptimizing: false,
  faceEnrollingId: null,
  faceUploadStatus: '',
  faceUploadError: '',
  faceStatus: null,
  faceStatusLoading: false,
  faceStatusError: '',
  activePage: 'run',
  mapView: { scale: 1, x: 0, y: 0 },
  customDesign: null,
  customMap: {
    image: '', center: null, zoom: 17, width: 800, height: 600,
    loading: false, error: '', fingerprint: '',
  },
  customMapRequest: 0,
  customError: '',
  customSaving: false,
  customResetting: false,
  historyTab: 'remote',
  remoteHistory: {
    records: [], loading: false, loaded: false, error: '',
    snapshot: false, snapshotAt: '', warning: '',
  },
  remoteHistoryRequest: 0,
  selectedRemoteId: null,
  replayDetail: null,
  replayDetailLoading: false,
  replayDetailError: '',
  replayStarting: false,
  settingsReturnPage: 'run',
  noticeOpen: false,
};

let saveChain = Promise.resolve();

async function apiRequest(path, { method = 'GET', body } = {}) {
  const options = { method, headers: {} };
  if (body !== undefined) {
    options.headers['Content-Type'] = 'application/json';
    options.body = JSON.stringify(body);
  }
  let response;
  try {
    response = await fetch(path, options);
  } catch (_error) {
    throw new ApiError('无法连接本地工作台，请确认程序仍在运行', 'network_error');
  }
  let payload;
  try {
    payload = await response.json();
  } catch (_error) {
    throw new ApiError('本地工作台返回了无法识别的响应', 'bad_response', response.status);
  }
  if (!response.ok || !payload.ok) {
    const detail = payload && payload.error;
    throw new ApiError(
      (detail && detail.message) || `请求失败（${response.status}）`,
      (detail && detail.code) || 'error',
      response.status,
    );
  }
  return payload.data;
}

function toast(message, tone = 'info', duration = 3000) {
  const stack = $('toastStack');
  if (!stack) return;
  const item = document.createElement('div');
  item.className = 'toast';
  item.dataset.tone = tone;
  item.textContent = message;
  stack.appendChild(item);
  window.setTimeout(() => {
    item.classList.add('leaving');
    window.setTimeout(() => item.remove(), 260);
  }, duration);
}

function setNoticeBackgroundInert(inert) {
  const topbar = document.querySelector('.topbar');
  const appBody = document.querySelector('.app-body');
  if (topbar) topbar.inert = inert;
  if (appBody) appBody.inert = inert;
}

function openNotice() {
  const dialog = $('noticeDialog');
  const backdrop = $('noticeBackdrop');
  if (!dialog || !backdrop) return;
  state.noticeOpen = true;
  backdrop.classList.add('open');
  dialog.classList.add('open');
  dialog.setAttribute('aria-hidden', 'false');
  setNoticeBackgroundInert(true);
  const focusConfirm = () => {
    if (state.noticeOpen) $('noticeConfirm').focus({ preventScroll: true });
  };
  focusConfirm();
  window.requestAnimationFrame(focusConfirm);
  window.setTimeout(focusConfirm, 60);
}

function closeNotice() {
  const dialog = $('noticeDialog');
  const backdrop = $('noticeBackdrop');
  if (!dialog || !state.noticeOpen) return;
  state.noticeOpen = false;
  dialog.classList.remove('open');
  backdrop.classList.remove('open');
  dialog.setAttribute('aria-hidden', 'true');
  setNoticeBackgroundInert(false);
  const main = document.querySelector('main.page');
  if (main) main.focus({ preventScroll: true });
}

function bindNotice() {
  $('noticeConfirm').addEventListener('click', closeNotice);
  $('dismissNotice').addEventListener('click', closeNotice);
  $('noticeBackdrop').addEventListener('click', closeNotice);
  $('noticeDialog').addEventListener('keydown', (event) => {
    if (event.key !== 'Tab') return;
    const focusable = [...$('noticeDialog').querySelectorAll('a[href], button:not(:disabled)')]
      .filter((node) => node.offsetParent !== null);
    if (!focusable.length) return;
    const first = focusable[0];
    const last = focusable[focusable.length - 1];
    if (event.shiftKey && document.activeElement === first) {
      event.preventDefault();
      last.focus();
    } else if (!event.shiftKey && document.activeElement === last) {
      event.preventDefault();
      first.focus();
    }
  });
}

function setSync(tone, text) {
  const box = $('syncState');
  box.dataset.state = tone;
  $('syncText').textContent = text;
}

function setRangeFill(element) {
  const min = Number(element.min);
  const max = Number(element.max);
  const value = Number(element.value);
  const percent = max > min ? ((value - min) / (max - min)) * 100 : 0;
  element.style.setProperty('--fill', `${Math.max(0, Math.min(100, percent))}%`);
}

function setOutput(id, text) {
  $(id).textContent = text;
}

function formatEditableNumber(value, digits = 2) {
  const number = Number(value);
  return Number.isFinite(number) ? String(Number(number.toFixed(digits))) : '';
}

function applyControls({ forceInputs = false } = {}) {
  if (!state.draft) return;
  const draft = state.draft;
  const limits = state.limits;
  const distSpec = limits.dist_km || FALLBACK_LIMITS.dist_km;
  const timeSpec = limits.duration_s || FALLBACK_LIMITS.duration_s;
  const pointsSpec = limits.n_points || FALLBACK_LIMITS.n_points;
  const marksSpec = limits.marks || FALLBACK_LIMITS.marks;
  const cadenceSpec = limits.cadence || FALLBACK_LIMITS.cadence;
  const customDistance = !!draft.custom_distance;
  const customDuration = !!draft.custom_duration;
  const customPace = !!draft.custom_pace;
  const customPoints = !!draft.custom_points;
  const syncCustomMode = (button, input, row, range, active, valueText) => {
    button.textContent = active ? '用滑块' : '自定义';
    button.classList.toggle('active', active);
    button.setAttribute('aria-pressed', active ? 'true' : 'false');
    button.title = active ? '切回默认滑块' : '切换到精确自定义输入';
    range.hidden = active;
    row.hidden = !active;
    input.disabled = !active;
    if (active && (forceInputs || document.activeElement !== input)) input.value = valueText;
  };

  const distance = $('distanceRange');
  distance.min = distSpec.min;
  distance.max = distSpec.max;
  distance.step = distSpec.step;
  distance.value = draft.dist_km;
  setRangeFill(distance);
  const distanceText = customDistance ? Number(draft.dist_km).toFixed(2) : Number(draft.dist_km).toFixed(1);
  setOutput('distanceOutput', distanceText);
  syncCustomMode($('distanceModeToggle'), $('distanceCustom'), $('distanceCustomRow'), distance,
    customDistance, formatEditableNumber(draft.dist_km, 2));

  const duration = $('durationRange');
  duration.min = timeSpec.min;
  duration.max = timeSpec.max;
  duration.step = timeSpec.step;
  duration.value = draft.duration_s;
  setRangeFill(duration);
  setOutput('durationOutput', String(draft.duration_s));
  setOutput('durationClock', formatDuration(draft.duration_s));
  syncCustomMode($('durationModeToggle'), $('durationCustom'), $('durationCustomRow'), duration,
    customDuration, String(draft.duration_s));

  const paceValue = derivePace(draft.dist_km, draft.duration_s);
  const pace = $('paceRange');
  const paceMin = (timeSpec.min / (60 * draft.dist_km)).toFixed(2);
  const paceMax = (timeSpec.max / (60 * draft.dist_km)).toFixed(2);
  pace.min = paceMin;
  pace.max = paceMax;
  pace.value = paceValue.toFixed(2);
  setRangeFill(pace);
  setOutput('paceOutput', paceValue.toFixed(2));
  const paceCustom = $('paceCustom');
  paceCustom.min = paceMin;
  paceCustom.max = paceMax;
  syncCustomMode($('paceModeToggle'), paceCustom, $('paceCustomRow'), pace,
    customPace, formatEditableNumber(paceValue, 2));
  $('paceHint').textContent = customPace
    ? '输入平均配速后会按当前距离反算并取整到秒；实际配速以显示值为准。'
    : '拖动配速会反向调整时长；距离变化不会偷偷改变时长。';

  const points = $('pointsRange');
  points.min = pointsSpec.min;
  points.max = pointsSpec.max;
  points.step = pointsSpec.step;
  points.value = draft.n_points;
  setRangeFill(points);
  setOutput('pointsOutput', String(draft.n_points));
  const pointsCustom = $('pointsCustom');
  pointsCustom.min = pointsSpec.min;
  pointsCustom.max = pointsSpec.max;
  syncCustomMode($('pointsModeToggle'), pointsCustom, $('pointsCustomRow'), points,
    customPoints, String(draft.n_points));

  const marks = $('marksRange');
  marks.min = marksSpec.min;
  marks.max = marksSpec.max;
  marks.step = marksSpec.step;
  marks.value = draft.marks;
  setRangeFill(marks);
  setOutput('marksOutput', String(draft.marks));

  const cadence = $('cadenceRange');
  cadence.min = cadenceSpec.min;
  cadence.max = cadenceSpec.max;
  cadence.step = cadenceSpec.step;
  cadence.value = draft.cadence;
  setRangeFill(cadence);
  setOutput('cadenceOutput', String(draft.cadence));
  const cadenceVariable = (draft.cadence_mode || 'variable') !== 'constant';
  document.querySelectorAll('[data-cadence-mode]').forEach((button) => {
    const active = button.dataset.cadenceMode === (cadenceVariable ? 'variable' : 'constant');
    button.classList.toggle('active', active);
    button.setAttribute('aria-pressed', active ? 'true' : 'false');
  });
  $('cadenceAutoBlock').hidden = !cadenceVariable;
  $('cadenceConstantBlock').hidden = cadenceVariable;
  const cadenceAutoText = $('cadenceAutoText');
  const planCadences = cadenceVariable && state.plan && state.plan.settings
    && state.plan.settings.cadence_mode === 'variable' && Array.isArray(state.plan.points)
    ? state.plan.points.map((point) => Number(point.cadence)).filter((value) => Number.isFinite(value) && value > 0)
    : [];
  if (planCadences.length) {
    const low = Math.min(...planCadences);
    const high = Math.max(...planCadences);
    const average = planCadences.reduce((sum, value) => sum + value, 0) / planCadences.length;
    const distinct = new Set(planCadences.map((value) => value.toFixed(1))).size;
    cadenceAutoText.textContent = `本次计划自动步频 ${low.toFixed(1)}–${high.toFixed(1)} spm，共 ${distinct} 个不同采样值，平均 ${average.toFixed(1)} spm；分段上报按各段实际均值变化。`;
  } else {
    cadenceAutoText.textContent = '自动变化：每轮在任务卡允许范围内自动选择基准并生成明显的步频起伏，无需手动填写。';
  }

  $('driftSwitch').checked = !!draft.drift;
  $('quickSwitch').checked = !!draft.quick_mode;
  setOutput('summaryNote', `${ROUTE_LABELS[draft.route] || draft.route} · ${draft.n_points} 轨迹点 · ${draft.marks} 个任务打卡点 · ${cadenceVariable ? '步频自动变化' : `固定步频 ${draft.cadence} spm`}`);

  setOutput('statDistance', distanceText);
  setOutput('statDuration', String(draft.duration_s));
  setOutput('statPace', paceValue.toFixed(2));
  setOutput('statPoints', String(state.plan ? state.plan.totalPoints : draft.n_points));
}

function currentStatus() {
  if (!state.online) return { tone: 'error', text: '连接中断' };
  if (state.job && state.job.status === 'running') {
    return { tone: 'running', text: state.job.kind === 'replay' ? '复现中' : '跑步中' };
  }
  if (state.planStatus === 'updating' || state.planStatus === 'loading') {
    return { tone: 'updating', text: '更新路线' };
  }
  if (state.planStatus === 'needs_login') return { tone: 'idle', text: '待登录' };
  if (state.job && state.job.status === 'unqualified') {
    return { tone: 'error', text: state.job.kind === 'replay' ? '复现未合格' : '未合格' };
  }
  if (state.job && state.job.status === 'failed') return { tone: 'error', text: '需要处理' };
  if (state.planStatus === 'error') return { tone: 'error', text: '无法预览' };
  if (state.job && state.job.status === 'succeeded') {
    if (state.job.kind === 'replay' && state.planStatus === 'ready') return { tone: 'ready', text: '就绪' };
    return { tone: 'success', text: state.job.kind === 'replay' ? '复现完成' : '已完成' };
  }
  if (state.config && !state.config.passwordConfigured) return { tone: 'idle', text: '待配置' };
  if (state.planStatus === 'ready') return { tone: 'ready', text: '就绪' };
  return { tone: 'idle', text: '正在连接' };
}

function currentTask() {
  return state.task || (state.plan && state.plan.task) || null;
}

function faceRequirementIssue() {
  const task = currentTask();
  if (!task || task.runFaceStatus !== 'Y') return '';
  if (state.faceUsableCount === 0) {
    if (state.faceCount > 0) {
      return '本机人脸照片不在学校要求的 10–250 KB 范围内，请先打开「人脸核验」点击“自动压缩这些照片”';
    }
    return '当前跑区需要人脸核验，请先打开「人脸核验」上传至少一张照片';
  }
  if (state.faceEnrollmentStale) {
    return '本机照片已在录入后更换，学校底照仍是之前那张；请先打开「人脸核验」，在当前照片上点“录入这张”重新提交';
  }
  return '';
}

function faceRequirementMissing() {
  return !!faceRequirementIssue();
}

function computeEligibility() {
  if (!state.config || !state.draft || !state.config.rules) return null;
  const task = currentTask();
  const available = task && Array.isArray(task.checkpoints) ? task.checkpoints.length : null;
  return evaluateRequirements(state.draft, state.config.gender, state.config.rules, available,
    state.config.taskRules || null, new Date());
}

function renderEligibility() {
  const banner = $('eligibilityBanner');
  const check = computeEligibility();
  state.check = check;
  if (!check) {
    banner.dataset.state = 'passed';
    return;
  }
  const rule = state.config.rules.genders.find((item) => item.id === state.config.gender)
    || state.config.rules.genders[0];
  const faceBlocked = faceRequirementMissing();
  const ready = check.passed && !faceBlocked;
  banner.dataset.state = ready ? 'passed' : 'failed';
  setOutput('checkTitle', ready ? '检查通过' : '检查未通过');
  setOutput('checkStandardBadge', `${rule.label}标准`);
  if (ready) {
    setOutput('checkSummary', `当前设置符合${rule.label}要求，可以开始跑步。`);
  } else {
    const count = (check.passed ? 0 : check.reasons.length) + (faceBlocked ? 1 : 0);
    setOutput('checkSummary', `当前还未满足全部条件，请处理以下 ${count} 项：`);
  }
  setOutput('checkRuleLine',
    `至少 ${rule.minMarks} 个打卡点 · 至少 ${rule.minDistanceKm.toFixed(1)} 公里 · `
    + `${rule.maxMinutes.toFixed(2)} 分钟内完成 · 配速 ${rule.paceMin.toFixed(1)}–${rule.paceMax.toFixed(1)} min/km · 每日 ${state.config.rules.latestTime || '22:00'} 前`);
  const tr = state.config.taskRules;
  const taskLine = $('checkTaskLine');
  if (tr) {
    const bits = [];
    if (tr.minDistanceKm || tr.maxDistanceKm) bits.push(`里程 ${tr.minDistanceKm ?? '不限'}–${tr.maxDistanceKm ?? '不限'} km`);
    if (tr.minPace || tr.maxPace) bits.push(`配速 ${tr.minPace ?? '不限'}–${tr.maxPace ?? '不限'}`);
    if (tr.minCadence || tr.maxCadence) bits.push(`步频 ${tr.minCadence ?? '不限'}–${tr.maxCadence ?? '不限'}`);
    const latest = state.config.rules.latestTime || '22:00';
    const effectiveEnd = tr.dayEnd && tr.dayEnd < latest ? tr.dayEnd : latest;
    if (tr.dayStart || tr.dayEnd || latest) bits.push(`有效时段 ${tr.dayStart || '00:00'}–${effectiveEnd}（最晚 22:00）`);
    bits.push('任务卡约束已启用');
    taskLine.textContent = bits.join(' · ');
    taskLine.hidden = false;
  } else {
    taskLine.hidden = true;
    taskLine.textContent = '';
  }
  const list = $('checkReasons');
  list.replaceChildren();
  const faceIssue = faceRequirementIssue();
  const blockers = [
    ...(check.passed ? [] : check.reasons),
    ...(faceIssue ? [faceIssue] : []),
  ];
  for (const reason of blockers) {
    const item = document.createElement('li');
    item.textContent = reason;
    list.appendChild(item);
  }
  list.hidden = blockers.length === 0;
  document.querySelectorAll('#genderSegmented button').forEach((button) => {
    button.classList.toggle('active', button.dataset.gender === state.config.gender);
    button.disabled = !!(state.job && state.job.status === 'running');
  });
}

function renderStatus() {
  const status = currentStatus();
  $('statusPill').dataset.tone = status.tone;
  setOutput('statusText', status.text);
}

function renderTask() {
  const task = currentTask();
  setOutput('taskName', task ? task.name : '尚未同步');
  setOutput('taskIdText', task && task.id
    ? `任务 ID ${task.id}${task.runFaceStatus === 'Y' ? ' · 需人脸核验' : ''}`
    : '等待任务卡');
  setOutput('heroPeriodKm', task && task.periodKm !== undefined && task.periodKm !== '' ? task.periodKm : '--');
  setOutput('heroQualifiedCount',
    task && task.qualifiedCount !== undefined && task.qualifiedCount !== '' ? task.qualifiedCount : '--');
  const targetKm = task && task.targetKm && task.targetKm !== '--' ? task.targetKm : '';
  setOutput('heroPeriodNote', targetKm ? `本期累计 · 目标 ${targetKm} km` : '学校任务卡累计');
  setOutput('heroTarget', task && task.targetCount ? `本期目标 ${task.targetCount} 次` : '目标 -- 次');
  const taskChip = $('taskChip');
  if (task && task.id) {
    const dayLimit = task.dayLimitKm && task.dayLimitKm !== '--'
      ? ` · 单日计入上限 ${task.dayLimitKm} km` : '';
    taskChip.title = `${task.name} · ${task.id}${task.runFaceStatus === 'Y' ? ' · 需人脸核验' : ''}${dayLimit}`;
  } else {
    taskChip.removeAttribute('title');
  }
}

function renderStartButton() {
  const button = $('startButton');
  const label = $('startLabel');
  const note = $('actionNote');
  const config = state.config;
  if (!config) {
    button.disabled = true;
    label.textContent = '正在读取';
    return;
  }
  let mode = 'ready';
  let text = '开始跑步';
  let actionNote = state.plan && state.plan.checkpointPolicy === 'free'
    ? '纯自定义路线：不强制任务打卡，可能影响合格判定'
    : '预览与正式执行使用同一份计划';
  let disabled = false;
  let loading = false;
  const check = computeEligibility();
  if (state.busy) {
    disabled = true; loading = true; text = '正在启动';
  } else if (state.job && state.job.status === 'running') {
    mode = 'running'; disabled = true; loading = true;
    text = state.job.kind === 'replay' ? '正在复现历史记录' : '正在跑步';
    actionNote = state.job.message || '任务正在后台执行';
  } else if (!config.passwordConfigured || !config.username) {
    mode = 'configure'; text = '先配置账号';
    actionNote = '填写账号与学校后，会自动生成第一份路线';
  } else if (state.planStatus === 'needs_login') {
    mode = 'configure'; text = '登录学校账号';
    actionNote = `已选择「${config.schoolName}」，请确认账号密码并登录`;
  } else if (check && !check.passed) {
    mode = 'blocked'; disabled = true; text = '检查未通过';
    actionNote = `还有 ${check.reasons.length} 项未达标，请按上方提示调整`;
  } else if (faceRequirementMissing()) {
    mode = 'blocked'; disabled = true;
    text = state.faceUsableCount === 0
      ? (state.faceCount > 0 ? '先优化人脸照片' : '先上传人脸照片')
      : '先更新人脸底照';
    actionNote = faceRequirementIssue();
  } else if (state.planStatus === 'updating' || state.planStatus === 'loading') {
    disabled = true; loading = true; text = '正在生成路线';
    actionNote = '参数保存后，预览会同步更新';
  } else if (state.planStatus === 'error') {
    if (state.planErrorCode === 'auth_failed') {
      mode = 'configure'; text = '检查账号设置';
    } else {
      text = '重新生成预览';
    }
    actionNote = state.planError || '暂时无法生成路线，请稍后重试';
  } else if (state.job && state.job.status === 'succeeded') {
    mode = 'success'; text = '再次跑步'; actionNote = state.job.message || '上一轮已完成';
  } else if (state.job && state.job.status === 'failed') {
    text = '重新尝试'; actionNote = state.job.message || '上一轮未完成';
  } else if (state.job && state.job.status === 'unqualified') {
    if (state.plan && state.job.planId !== state.plan.id) {
      text = '重新开始'; actionNote = '新计划已通过检查，可以再次尝试';
    } else {
      mode = 'blocked'; disabled = true; text = '本次未合格';
      actionNote = '请根据结果调整参数，生成新计划后再试';
    }
  } else if (state.planStatus !== 'ready' || !state.plan) {
    disabled = true; loading = true; text = '正在准备';
  }
  button.dataset.mode = mode;
  button.disabled = disabled;
  button.classList.toggle('loading', loading);
  label.textContent = text;
  note.textContent = actionNote;
}

function svgElement(tag, attributes = {}) {
  const node = document.createElementNS(SVG_NS, tag);
  for (const [key, value] of Object.entries(attributes)) {
    node.setAttribute(key, String(value));
  }
  return node;
}

function renderPlanSvg(svg, plan, { gradientId = 'routeGradient', withRunner = true } = {}) {
  svg.replaceChildren();
  const checkpoints = (plan.checkpoints || (plan.task && plan.task.checkpoints) || []).map((item) => ({
    lon: Number(item.lon), lat: Number(item.lat),
  }));
  const projection = projectRoute(plan.points, checkpoints, 800, 520, 76);
  if (!projection.path) return projection;

  const defs = svgElement('defs');
  const gradient = svgElement('linearGradient', {
    id: gradientId, x1: '0%', y1: '0%', x2: '100%', y2: '100%',
  });
  gradient.appendChild(svgElement('stop', { offset: '0%', 'stop-color': '#1f5fcc' }));
  gradient.appendChild(svgElement('stop', { offset: '54%', 'stop-color': '#117e91' }));
  gradient.appendChild(svgElement('stop', { offset: '100%', 'stop-color': '#167a57' }));
  defs.appendChild(gradient);
  svg.appendChild(defs);

  svg.appendChild(svgElement('path', { d: projection.path, class: 'route-shadow' }));
  svg.appendChild(svgElement('path', {
    d: projection.path, class: 'route-path', pathLength: '1',
    ...(gradientId === 'routeGradient' ? {} : { style: `stroke: url(#${gradientId})` }),
  }));
  svg.appendChild(svgElement('path', {
    d: projection.path, class: 'route-progress',
    ...(withRunner ? { id: 'routeProgressPath' } : { style: 'display:none' }), pathLength: '1',
  }));

  const required = new Set(plan.requiredCheckpoints || []);
  projection.checkpoints.forEach((point, index) => {
    const isRequired = required.has(index);
    const group = svgElement('g', { class: isRequired ? 'checkpoint required' : 'checkpoint' });
    group.appendChild(svgElement('circle', {
      cx: point.x, cy: point.y, r: isRequired ? 15 : 6.5, class: 'checkpoint-ring',
    }));
    group.appendChild(svgElement('circle', {
      cx: point.x, cy: point.y, r: isRequired ? 9.5 : 4, class: 'checkpoint-core',
    }));
    if (isRequired) {
      const text = svgElement('text', { x: point.x, y: point.y + 0.5, class: 'checkpoint-text' });
      text.textContent = String(index + 1);
      group.appendChild(text);
    }
    svg.appendChild(group);
  });

  const first = projection.points[0];
  const last = projection.points[projection.points.length - 1];
  if (first) {
    svg.appendChild(svgElement('circle', { cx: first.x, cy: first.y, r: 11, class: 'start-ring' }));
    svg.appendChild(svgElement('circle', { cx: first.x, cy: first.y, r: 6, class: 'start-dot' }));
  }
  if (last) {
    svg.appendChild(svgElement('circle', { cx: last.x, cy: last.y, r: 10, class: 'end-ring' }));
    svg.appendChild(svgElement('circle', { cx: last.x, cy: last.y, r: 4.5, class: 'end-dot' }));
  }

  if (withRunner) {
    const runner = svgElement('g', { id: 'runnerGroup', style: 'display:none' });
    runner.appendChild(svgElement('circle', { id: 'runnerHalo', r: 9, class: 'runner-halo' }));
    runner.appendChild(svgElement('circle', { id: 'runnerDot', r: 6.5, class: 'runner-dot' }));
    svg.appendChild(runner);
  }
  return projection;
}

function buildRouteSvg(plan) {
  const projection = renderPlanSvg($('routeSvg'), plan);
  state.routeProjection = projection;
  if (!projection.path) return;
}

function updateRunner(plan) {
  const group = $('routeSvg').querySelector('#runnerGroup');
  if (!group) return;
  const job = state.job;
  if (!job || job.planId !== plan.id || !job.status
      || (job.status !== 'running' && job.status !== 'succeeded') || !state.routeProjection) {
    group.style.display = 'none';
    const inactive = $('routeSvg').querySelector('#routeProgressPath');
    if (inactive) inactive.style.opacity = '0';
    return;
  }
  const points = state.routeProjection.points;
  if (!points.length) return;
  let fraction = 0;
  if (job.status === 'succeeded') {
    fraction = 1;
  } else {
    const total = Math.max(1, job.totalPoints || points.length);
    const uploaded = Math.max(0, job.progressPoints || 0);
    fraction = total > 1 ? Math.max(0, uploaded - 1) / (total - 1) : 0;
  }
  const index = Math.max(0, Math.min(points.length - 1, Math.round(fraction * (points.length - 1))));
  const point = points[index];
  const progress = $('routeSvg').querySelector('#routeProgressPath');
  if (progress) {
    progress.style.opacity = '1';
    progress.style.strokeDasharray = `${fraction} 1`;
  }
  for (const id of ['runnerHalo', 'runnerDot']) {
    const dot = $('routeSvg').querySelector(`#${id}`);
    if (dot) {
      dot.setAttribute('cx', String(point.x));
      dot.setAttribute('cy', String(point.y));
    }
  }
  group.style.display = '';
}

function mapBadge(plan) {
  const job = state.job;
  if (job && plan && job.planId === plan.id) {
    if (job.status === 'running') return { mode: 'running', text: '正在执行' };
    if (job.status === 'succeeded') return { mode: 'success', text: '本轮已完成' };
    if (job.status === 'unqualified') return { mode: 'error', text: '成绩未合格' };
    if (job.status === 'failed') return { mode: 'error', text: '执行未完成' };
  }
  return { mode: 'plan', text: '计划预览' };
}

function renderMap() {
  const windowEl = $('mapWindow');
  const svg = $('routeSvg');
  const plan = state.plan;
  if (state.planStatus === 'ready' && plan && plan.points && plan.points.length) {
    windowEl.dataset.state = 'ready';
    if (state.renderedPlanId !== plan.id) {
      buildRouteSvg(plan);
      state.renderedPlanId = plan.id;
    }
    updateRunner(plan);
    const badge = mapBadge(plan);
    $('mapBadge').dataset.mode = badge.mode;
    setOutput('mapBadgeText', badge.text);
    const label = ROUTE_LABELS[plan.settings.route] || plan.settings.route;
    setOutput('routeSub', `${plan.task.name} · ${label} · ${plan.id}`);
    return;
  }
  state.renderedPlanId = null;
  state.routeProjection = null;
  svg.replaceChildren();
  const loading = state.planStatus === 'updating' || state.planStatus === 'loading';
  windowEl.dataset.state = loading ? 'loading' : 'empty';
  $('mapBadge').dataset.mode = 'plan';
  setOutput('mapBadgeText', '计划预览');
  if (loading) {
    setOutput('emptyTitle', '正在生成路线');
    setOutput('emptyCopy', '正在根据当前参数与任务打卡点构建同一份可执行计划…');
    setOutput('routeSub', '正在生成可执行计划…');
  } else if (state.planStatus === 'error') {
    setOutput('emptyTitle', '暂时无法生成路线');
    setOutput('emptyCopy', state.planError || '请同步任务卡后重试。');
    setOutput('routeSub', '路线预览暂不可用');
  } else if (state.planStatus === 'needs_login') {
    setOutput('emptyTitle', '学校已切换，等待登录');
    setOutput('emptyCopy', `已匹配「${state.config.schoolName}」的编号和接口地址。填写该学校的账号密码即可生成路线。`);
    setOutput('routeSub', `${state.config.schoolName} · 待登录`);
  } else if (state.config && !state.config.passwordConfigured) {
    setOutput('emptyTitle', '先连接你的学校账号');
    setOutput('emptyCopy', '点右上角设置，填写账号与学校信息。保存登录后会在这里自动生成路线。');
    setOutput('routeSub', '等待账号配置');
  } else {
    setOutput('emptyTitle', '等待生成路线');
    setOutput('emptyCopy', '同步任务卡后，会自动在参数旁生成预览。');
    setOutput('routeSub', '暂无计划');
  }
}

const STAGE_LABELS = {
  queued: '准备任务',
  starting: '准备任务',
  start: '创建跑步记录',
  split: '上传轨迹分段',
  finish: '提交跑步结果',
  done: '本轮完成',
};

function renderProgress() {
  const card = $('progressCard');
  const job = state.job;
  if (!job) {
    card.dataset.state = 'idle';
    setOutput('progressEyebrow', '任务状态');
    setOutput('progressTitle', '等待开始');
    setOutput('progressCount', '0 / 0');
    $('progressBar').style.width = '0%';
    if (state.config && !state.config.passwordConfigured) {
      setOutput('progressMessage', '先在设置中填写账号与学校信息。');
    } else if (state.planStatus === 'needs_login') {
      setOutput('progressMessage', `请先登录「${state.config.schoolName}」账号，再生成路线。`);
    } else if (state.planStatus === 'error') {
      setOutput('progressMessage', state.planError || '预览暂不可用，请检查设置后重试。');
    } else {
      setOutput('progressMessage', '路线准备好后，点击左侧「开始跑步」。');
    }
    return;
  }
  if (job.kind === 'replay') {
    const replayTotal = Math.max(0, Number(job.totalPoints) || 0);
    const replayDone = Math.max(0, Number(job.progressPoints) || 0);
    const record = job.recordId ? ' · 已创建新的学校记录' : '';
    const source = job.sourceTitle ? `历史成绩《${job.sourceTitle}》` : '所选历史成绩';
    if (job.status === 'running') {
      card.dataset.state = 'running';
      setOutput('progressEyebrow', '正在复现');
      setOutput('progressTitle', STAGE_LABELS[job.stage] || '正在复现');
      setOutput('progressCount', `${replayDone} / ${replayTotal}`);
      $('progressBar').style.width = `${replayTotal ? Math.max(4, Math.min(100, (replayDone / replayTotal) * 100)) : job.stage === 'finish' ? 88 : 6}%`;
      setOutput('progressMessage', `${source} · ${job.message || '正在按原始轨迹复现…'}`);
    } else if (job.status === 'succeeded') {
      card.dataset.state = 'succeeded';
      setOutput('progressEyebrow', '复现已完成');
      setOutput('progressTitle', '复现已完成');
      setOutput('progressCount', `${replayTotal} / ${replayTotal}`);
      $('progressBar').style.width = '100%';
      setOutput('progressMessage', `${source}${record} · ${job.message || '复现完成'}`);
    } else if (job.status === 'unqualified') {
      card.dataset.state = 'failed';
      setOutput('progressEyebrow', '复现未合格');
      setOutput('progressTitle', '复现结果未合格');
      setOutput('progressCount', `${replayTotal} / ${replayTotal}`);
      $('progressBar').style.width = '100%';
      setOutput('progressMessage', `${source}${record} · ${job.message || '服务端判定未合格'}`);
    } else {
      card.dataset.state = 'failed';
      setOutput('progressEyebrow', '复现需处理');
      setOutput('progressTitle', '复现未完成');
      setOutput('progressCount', `${replayDone} / ${replayTotal}`);
      $('progressBar').style.width = `${replayTotal ? Math.max(3, Math.min(100, (replayDone / replayTotal) * 100)) : 12}%`;
      setOutput('progressMessage', `${source}${record} · ${job.message || '复现失败'}`);
    }
    return;
  }
  const total = Math.max(0, Number(job.totalPoints) || 0);
  const uploaded = Math.max(0, Number(job.progressPoints) || 0);
  coerce: {
    if (job.status === 'running') {
      card.dataset.state = 'running';
      setOutput('progressEyebrow', '正在跑步');
      setOutput('progressTitle', STAGE_LABELS[job.stage] || '执行中');
      setOutput('progressCount', `${uploaded} / ${total}`);
      $('progressBar').style.width = `${total ? Math.min(100, (uploaded / total) * 100) : job.stage === 'finish' ? 86 : 6}%`;
      setOutput('progressMessage', job.message || '任务正在后台执行…');
      break coerce;
    }
    if (job.status === 'succeeded') {
      card.dataset.state = 'succeeded';
      setOutput('progressEyebrow', '已完成');
      setOutput('progressTitle', '本轮已完成');
      setOutput('progressCount', `${total} / ${total}`);
      $('progressBar').style.width = '100%';
      const record = job.recordId ? ` · 记录 ${job.recordId}` : '';
      setOutput('progressMessage', `${job.message || '跑步完成'}${record}`);
      break coerce;
    }
    if (job.status === 'unqualified') {
      card.dataset.state = 'failed';
      setOutput('progressEyebrow', '未合格');
      setOutput('progressTitle', '本次未合格');
      setOutput('progressCount', `${total} / ${total}`);
      $('progressBar').style.width = '100%';
      const record = job.recordId ? ` · 记录 ${job.recordId}` : '';
      setOutput('progressMessage', `${job.message || '成绩不合格'}${record}`);
      break coerce;
    }
    if (job.status === 'failed') {
      card.dataset.state = 'failed';
      setOutput('progressEyebrow', '需要处理');
      setOutput('progressTitle', '执行未完成');
      setOutput('progressCount', `${uploaded} / ${total}`);
      $('progressBar').style.width = `${total ? Math.max(3, Math.min(100, (uploaded / total) * 100)) : 12}%`;
      setOutput('progressMessage', `${job.message || '任务失败'}${job.errorCode ? ` · ${job.errorCode}` : ''}`);
      break coerce;
    }
    card.dataset.state = 'idle';
    setOutput('progressEyebrow', '任务状态');
    setOutput('progressTitle', '等待开始');
    setOutput('progressCount', `0 / ${total}`);
    $('progressBar').style.width = '0%';
    setOutput('progressMessage', '路线准备好后，点击左侧「开始跑步」。');
  }
}

function syncSchoolInputs() {
  const config = state.config;
  if (!config) return;
  $('schoolIdInput').value = config.schoolId || '';
  $('schoolNameInput').value = config.schoolName || '';
  $('schoolUrlInput').value = config.schoolUrl || '';
}

function renderSettingsBadges() {
  const config = state.config;
  if (!config) return;
  const loginBadge = $('loginBadge');
  loginBadge.textContent = config.loggedIn ? '已登录' : '未登录';
  loginBadge.classList.toggle('off', !config.loggedIn);
  if (state.forcePasswordEntry) {
    $('passwordInput').placeholder = '请输入新学校的密码';
    $('passwordHint').textContent = '已切换学校，请填写该学校的账号和密码；验证成功后才会替换。';
  } else {
    $('passwordInput').placeholder = config.passwordConfigured ? '已保存，留空沿用' : '请输入密码';
    $('passwordHint').textContent = config.passwordConfigured
      ? '密码不回显；留空沿用，输入新密码会验证后再替换。'
      : '尚未保存密码，请输入密码。';
  }
  let host = '';
  try { host = new URL(config.schoolUrl, window.location.origin).hostname; } catch (_) {}
  setOutput('selectedSchoolName', config.schoolName || '未选择学校');
  setOutput('selectedSchoolMeta', `ID ${config.schoolId || '--'}${host ? ` · ${host}` : ''}`);
  const matchBadge = $('schoolMatchBadge');
  matchBadge.dataset.matched = config.schoolMatched ? 'true' : 'false';
  matchBadge.textContent = config.schoolMatched ? '目录已匹配' : '手动配置';
  $('schoolSelector').disabled = !!(state.job && state.job.status === 'running');
  setOutput('deviceNameText', config.device.name);
  setOutput('deviceIdText', config.device.id);
  $('autoDeviceSwitch').checked = !!config.autoRandomDevice;
  const badge = $('autoDeviceBadge');
  badge.textContent = config.autoRandomDevice ? '自动' : '手动';
  badge.classList.toggle('neutral', !config.autoRandomDevice);
  const amapBadge = $('amapKeyBadge');
  amapBadge.textContent = config.amapKeyConfigured
    ? (config.amapSecretConfigured ? 'Key + 密钥' : '仅 Key') : '未配置';
  amapBadge.classList.toggle('off', !config.amapKeyConfigured);
  $('amapKeyInput').placeholder = config.amapKeyConfigured ? '已保存，留空保持当前 Key' : '请输入高德 Web 服务 Key';
  $('amapSecretInput').placeholder = config.amapSecretConfigured
    ? '安全密钥已保存，留空保持当前密钥' : '请输入高德安全密钥（开启数字签名时必填）';
  $('amapKeyHint').textContent = config.amapKeyConfigured
    ? (config.amapSecretConfigured
      ? 'Key 与安全密钥已保存在本机且不回显；保存后会加载高德地图并按规则生成数字签名。'
      : 'Key 已保存；如果高德控制台开启了数字签名，还必须填写安全密钥。')
    : '未配置时高德真实路网不可用，本地规划使用离线坐标示意；请填写高德「Web服务」Key。';
}

function renderRouteManaged() {
  if (!state.config) return;
  const config = state.config;
  const plan = state.plan;
  const summary = $('routeManagedSummary');
  const note = $('routeManagedNote');
  if (!summary) return;
  const settings = (plan && plan.settings) || config.run;
  const custom = Array.isArray(config.customRouteIndices) ? config.customRouteIndices : [];
  const waypoints = Array.isArray(config.customRoutePoints) ? config.customRoutePoints : [];
  const includeCheckpoints = config.customRouteIncludeCheckpoints === true;
  const order = custom.length ? custom.map((index) => `第 ${index + 1} 点`).join(' → ') : '';
  if (config.routeSource === 'amap') {
    if (waypoints.length && !includeCheckpoints) {
      summary.textContent = '高德步行 · 纯自定义路线';
      note.textContent = `地图选点：${waypoints.length} 个自定义途经点 · 仅按手选点闭合 · 不强制任务打卡`;
    } else {
      summary.textContent = `高德步行 · ${settings.marks} 个任务打卡点`;
      note.textContent = waypoints.length
        ? `地图选点：${waypoints.length} 个自定义途经点 · 任务必踩点就近吸附`
        : (custom.length ? `自定义顺序：${order}` : '自动选点 · 在「定制路线」地图上点击添加途经点');
    }
  } else if (config.routeSource === 'local') {
    if (waypoints.length && !includeCheckpoints) {
      summary.textContent = '免费本地规划 · 纯自定义路线';
      note.textContent = `本地选点：${waypoints.length} 个自定义途经点 · 仅按手选点闭合 · 不强制任务打卡 · 路线本地计算`;
    } else {
      summary.textContent = `免费本地规划 · ${settings.marks} 个任务打卡点`;
      note.textContent = waypoints.length
        ? `本地选点：${waypoints.length} 个自定义途经点 · 任务必踩点就近吸附 · 路线本地计算`
        : '免费本地规划 · 在「定制路线」地图上点击添加途经点';
    }
  } else {
    summary.textContent = `${ROUTE_LABELS[settings.route] || settings.route} · ${settings.marks} 个任务打卡点`;
    note.textContent = custom.length ? `自定义顺序：${order}` : '默认系统规划 · 可在「定制路线」免费本地选点，或切换高德真实路网';
  }
}

function renderAll() {
  renderStatus();
  renderTask();
  renderMap();
  renderProgress();
  renderEligibility();
  renderStartButton();
  renderSettingsBadges();
  renderRouteManaged();
  if (state.activePage === 'customroute') renderCustomRoutePage();
}

function logTone(tag) {
  if (tag === 'FAIL' || tag === 'UNQUALIFIED') return 'error';
  if (tag === 'WARN') return 'warn';
  if (tag === 'DONE') return 'done';
  if (tag === 'AUTH') return 'success';
  return 'info';
}

function parseLogMessage(message) {
  const raw = String(message || '');
  const match = raw.match(/^\[([A-Z]+)\]\s*(.*)$/s);
  return { raw, tag: match ? match[1] : 'NET', text: match ? match[2] : raw };
}

function logTagLabel(tag) {
  return LOG_TAG_LABELS[tag] || tag || '信息';
}

function logTimeFromJob(job) {
  if (!job || !job.finishedAt) return '--:--:--';
  const moment = new Date(job.finishedAt);
  if (Number.isNaN(moment.getTime())) return '--:--:--';
  return moment.toLocaleTimeString('zh-CN', { hour12: false });
}

function finalJobSummary() {
  const job = state.job;
  if (!job || job.status === 'running' || job.status === 'idle') return null;
  const replay = job.kind === 'replay';
  const finished = logTimeFromJob(job);
  if (job.status === 'succeeded') {
    return {
      tone: 'done', label: replay ? '复现结果' : '本次结果', tag: '完成', time: finished,
      text: `${replay ? '历史复现完成' : '跑步完成'}${job.message ? `：${job.message}` : ''}`,
    };
  }
  if (job.status === 'unqualified') {
    return {
      tone: 'error', label: replay ? '复现结果' : '本次结果', tag: '未合格', time: finished,
      text: job.message || (replay ? '学校判定本次历史复现未合格' : '学校判定本次跑步成绩未合格'),
    };
  }
  return {
    tone: 'error', label: replay ? '复现结果' : '本次结果', tag: '未完成', time: finished,
    text: job.message || '执行没有完成，请查看下方记录',
  };
}

function renderLogResult() {
  const box = $('logResult');
  if (!box) return;
  const summary = finalJobSummary();
  box.hidden = !summary;
  if (!summary) return;
  box.dataset.tone = summary.tone === 'error' ? 'error' : 'done';
  setOutput('logResultLabel', summary.label);
  setOutput('logResultText', summary.text);
  setOutput('logResultTime', summary.time && summary.time !== '--:--:--' ? `结束于 ${summary.time}` : '');
}

function updateLogPill() {
  const pill = $('logToggle');
  const tagNode = $('logPillTag');
  const messageNode = $('logPillMessage');
  const timeNode = $('logPillTime');
  if (!pill || !tagNode || !messageNode || !timeNode) return;
  const logs = state.logs || [];
  const summary = finalJobSummary();
  if (summary) {
    // 最近一次任务已有结果时固定在折叠条和日志顶部，后续路线刷新不能把它冲掉。
    pill.dataset.tone = summary.tone;
    pill.dataset.final = 'true';
    tagNode.textContent = summary.tag;
    messageNode.textContent = summary.text;
    timeNode.textContent = summary.time;
    messageNode.title = summary.text;
  } else {
    pill.dataset.final = 'false';
    // 运行中优先展示最近一条人能看懂的步骤；网络原始报文只在展开后查看。
    const entry = [...logs].reverse().find((item) => parseLogMessage(item.message).tag !== 'NET')
    || logs[logs.length - 1] || null;
    if (!entry) {
      pill.dataset.tone = 'info';
      tagNode.textContent = '启动';
      messageNode.textContent = '等待执行步骤…';
      timeNode.textContent = '--:--:--';
      messageNode.title = '';
    } else {
      const parsed = parseLogMessage(entry.message);
      pill.dataset.tone = logTone(parsed.tag);
      tagNode.textContent = logTagLabel(parsed.tag);
      messageNode.textContent = parsed.text || parsed.raw;
      timeNode.textContent = entry.time || '--:--:--';
      messageNode.title = parsed.raw;
    }
  }
  renderLogResult();
  const useful = logs.filter((item) => parseLogMessage(item.message).tag !== 'NET').length;
  const network = logs.length - useful;
  $('logExpandedMeta').textContent = `有用记录 ${useful} 条${network ? ` · 网络明细 ${network} 条` : ''} · 实时`;
}

function applyLogNetworkPreference() {
  const dock = $('logDock');
  if (dock) dock.classList.toggle('hide-network', !state.showNetworkLogs);
  const toggle = $('showNetworkLogs');
  if (toggle) toggle.checked = !!state.showNetworkLogs;
}

function setShowNetworkLogs(enabled) {
  state.showNetworkLogs = !!enabled;
  try {
    window.localStorage.setItem(LOG_NETWORK_STORAGE_KEY, state.showNetworkLogs ? '1' : '0');
  } catch (_error) { /* 本地存储不可用时仅本次会话生效。 */ }
  applyLogNetworkPreference();
  updateLogPill();
}

function setLogExpanded(expanded) {
  state.logExpanded = !!expanded;
  const dock = $('logDock');
  if (!dock) return;
  dock.classList.toggle('open', state.logExpanded);
  dock.dataset.open = state.logExpanded ? 'true' : 'false';
  $('logToggle').setAttribute('aria-expanded', state.logExpanded ? 'true' : 'false');
  $('logToggle').setAttribute('aria-label', state.logExpanded ? '收起执行步骤与结果' : '展开执行步骤与结果');
  $('logPillActionText').textContent = state.logExpanded ? '收起' : '展开';
  $('logBackdrop').hidden = !state.logExpanded;
  updateLogPill();
  if (state.logExpanded) {
    window.requestAnimationFrame(() => {
      const list = $('logList');
      list.scrollTop = list.scrollHeight;
    });
  }
}

function appendLogs(entries, reset = false) {
  const list = $('logList');
  if (reset) {
    list.replaceChildren();
    state.logs = [];
  }
  if (!entries.length && !list.children.length && !reset) return;
  if (reset && !entries.length) {
    const empty = document.createElement('div');
    empty.className = 'log-empty';
    empty.textContent = '开始跑步或同步后，关键步骤与结果会显示在这里。';
    list.appendChild(empty);
    updateLogPill();
    return;
  }
  const empty = list.querySelector('.log-empty');
  if (empty) empty.remove();
  for (const entry of entries) {
    const parsed = parseLogMessage(entry.message);
    const row = document.createElement('div');
    row.className = `log-row${parsed.tag === 'NET' ? ' log-network' : ''}`;
    row.dataset.tone = logTone(parsed.tag);
    const time = document.createElement('span');
    time.className = 'log-time';
    time.textContent = entry.time || '';
    const label = document.createElement('span');
    label.className = 'log-tag';
    label.textContent = logTagLabel(parsed.tag);
    const body = document.createElement('span');
    body.className = 'log-message';
    body.textContent = parsed.text;
    row.append(time, label, body);
    list.appendChild(row);
    state.logs.push(entry);
  }
  while (state.logs.length > 500) state.logs.shift();
  list.scrollTop = list.scrollHeight;
  updateLogPill();
}

function applyServerState(data, { full = true } = {}) {
  if (full) {
    state.config = data.config;
    state.limits = { ...clone(FALLBACK_LIMITS), ...(data.config.limits || {}) };
    state.draft = clone(data.config.run);
    state.plan = data.plan || null;
    state.job = data.job || null;
    state.task = state.plan ? state.plan.task : null;
    state.historyStats = data.historyStats || null;
    state.schedulerStatus = data.scheduler || null;
    state.batch = data.batch || null;
    state.faceCount = Number.isInteger(data.faceCount) ? data.faceCount : 0;
    state.faceUsableCount = Number.isInteger(data.faceUsableCount)
      ? data.faceUsableCount : state.faceCount;
    state.faceEnrollmentStale = data.faceEnrollmentStale === true;
    state.faceLimit = data.faceLimit || 20;
    state.faceMinBytes = data.faceMinBytes || state.faceMinBytes;
    state.faceMaxBytes = data.faceMaxBytes || state.faceMaxBytes;
    if (data.appVersion) {
      document.querySelectorAll('[data-app-version]').forEach((node) => {
        node.textContent = `EASYRUN ${data.appVersion}`;
      });
    }
    state.nextLogIndex = data.nextLogIndex || 0;
    appendLogs(data.logs || [], true);
  }
}

function schedulePlan(delay = 160, refreshTask = false) {
  state.wantTaskRefresh = state.wantTaskRefresh || refreshTask;
  window.clearTimeout(state.planTimer);
  state.planStatus = 'updating';
  renderAll();
  state.planTimer = window.setTimeout(() => {
    const force = state.wantTaskRefresh;
    state.wantTaskRefresh = false;
    void refreshPlan(force);
  }, delay);
}

async function refreshPlan(refreshTask = false) {
  if (state.pendingSaves > 0) {
    schedulePlan(60, refreshTask);
    return;
  }
  const sequence = ++state.planSequence;
  state.planStatus = 'loading';
  state.planError = '';
  state.planErrorCode = '';
  setSync('saving', '更新预览');
  renderAll();
  try {
    const data = await apiRequest('/api/plan', { method: 'POST', body: { refresh_task: !!refreshTask } });
    if (sequence !== state.planSequence) return;
    state.config = data.config;
    state.plan = data.plan;
    state.task = data.plan.task;
    state.planStatus = 'ready';
    if (state.pendingSaves === 0) {
      state.draft = clone(data.config.run);
      applyControls();
    }
    setSync('ready', '已同步');
    renderAll();
  } catch (error) {
    if (sequence !== state.planSequence) return;
    state.planStatus = 'error';
    state.planError = error.message || '无法生成路线';
    state.planErrorCode = error.code || 'error';
    setSync('error', '同步失败');
    renderAll();
    if (refreshTask) toast(`同步任务卡失败：${error.message}`, 'error');
  }
}

function queueSave(patch) {
  if (state.pendingSaves === 0) state.saveHadError = false;
  state.pendingSaves += 1;
  setSync('saving', '正在保存');
  renderStatus();
  saveChain = saveChain.then(async () => {
    try {
      const data = await apiRequest('/api/config', { method: 'POST', body: patch });
      state.config = data.config;
    } catch (error) {
      state.saveHadError = true;
      state.saveError = error.message;
    } finally {
      state.pendingSaves -= 1;
      if (state.pendingSaves === 0) {
        if (state.saveHadError) {
          toast(`参数保存失败：${state.saveError}`, 'error');
          state.saveHadError = false;
          if (state.config) {
            state.draft = clone(state.config.run);
            applyControls();
          }
          setSync('error', '保存失败');
          schedulePlan(0, false);
        } else {
          schedulePlan(160, false);
        }
      }
    }
  });
  return saveChain;
}

function onDraftChanged(patch, delay = 0) {
  state.planSequence += 1;
  state.planStatus = 'updating';
  state.planError = '';
  state.planErrorCode = '';
  applyControls();
  if (delay > 0) {
    window.clearTimeout(state.planTimer);
  }
  renderAll();
  void queueSave(patch);
}

function applyMapView() {
  const view = state.mapView;
  $('routeSvg').style.transform = `translate(${view.x}px, ${view.y}px) scale(${view.scale})`;
}

function zoomRouteMap(delta) {
  const next = Math.min(3, Math.max(1, state.mapView.scale + delta));
  state.mapView.scale = next;
  if (next === 1) {
    state.mapView.x = 0;
    state.mapView.y = 0;
  }
  applyMapView();
}

function resetRouteMap() {
  state.mapView = { scale: 1, x: 0, y: 0 };
  applyMapView();
}

function bindMapInteractions() {
  $('mapZoomIn').addEventListener('click', (event) => { event.stopPropagation(); zoomRouteMap(0.25); });
  $('mapZoomOut').addEventListener('click', (event) => { event.stopPropagation(); zoomRouteMap(-0.25); });
  $('mapZoomReset').addEventListener('click', (event) => { event.stopPropagation(); resetRouteMap(); });
  const windowEl = $('mapWindow');
  windowEl.addEventListener('wheel', (event) => {
    if (!windowEl.dataset.state || windowEl.dataset.state !== 'ready') return;
    event.preventDefault();
    zoomRouteMap(event.deltaY < 0 ? 0.2 : -0.2);
  }, { passive: false });
  let drag = null;
  windowEl.addEventListener('pointerdown', (event) => {
    if (windowEl.dataset.state !== 'ready' || event.target.closest('.map-controls')) return;
    drag = { x: event.clientX, y: event.clientY, originX: state.mapView.x, originY: state.mapView.y };
    windowEl.classList.add('dragging');
    if (windowEl.setPointerCapture) windowEl.setPointerCapture(event.pointerId);
  });
  windowEl.addEventListener('pointermove', (event) => {
    if (!drag) return;
    state.mapView.x = drag.originX + (event.clientX - drag.x);
    state.mapView.y = drag.originY + (event.clientY - drag.y);
    applyMapView();
  });
  const endDrag = () => { drag = null; windowEl.classList.remove('dragging'); };
  windowEl.addEventListener('pointerup', endDrag);
  windowEl.addEventListener('pointercancel', endDrag);
}

function bindControls() {
  const limits = () => state.limits;
  $('distanceRange').addEventListener('input', (event) => {
    state.draft = withDistance(state.draft, event.target.value, limits());
    onDraftChanged({ dist_km: state.draft.dist_km });
  });
  $('durationRange').addEventListener('input', (event) => {
    state.draft = withDuration(state.draft, event.target.value, limits());
    onDraftChanged({ duration_s: state.draft.duration_s });
  });
  $('paceRange').addEventListener('input', (event) => {
    state.draft = withPace(state.draft, event.target.value, limits());
    onDraftChanged({ duration_s: state.draft.duration_s });
  });
  $('pointsRange').addEventListener('input', (event) => {
    state.draft = withIntegerSetting(state.draft, 'n_points', event.target.value, limits());
    onDraftChanged({ n_points: state.draft.n_points });
  });
  $('marksRange').addEventListener('input', (event) => {
    state.draft = withIntegerSetting(state.draft, 'marks', event.target.value, limits());
    onDraftChanged({ marks: state.draft.marks });
  });
  $('cadenceRange').addEventListener('input', (event) => {
    state.draft = withIntegerSetting(state.draft, 'cadence', event.target.value, limits());
    onDraftChanged({ cadence: state.draft.cadence });
  });
  document.querySelectorAll('[data-custom-toggle]').forEach((button) => {
    button.addEventListener('click', () => {
      if (!state.draft) return;
      const key = button.dataset.customToggle;
      const enabling = !state.draft[key];
      const patch = { [key]: enabling };
      state.draft = { ...state.draft, [key]: enabling };
      if (!enabling) {
        if (key === 'custom_distance') {
          state.draft = withDistance(state.draft, state.draft.dist_km, limits());
          patch.dist_km = state.draft.dist_km;
        } else if (key === 'custom_duration') {
          state.draft = withDuration(state.draft, state.draft.duration_s, limits());
          patch.duration_s = state.draft.duration_s;
        } else if (key === 'custom_pace' && !state.draft.custom_duration) {
          state.draft = withDuration(state.draft, state.draft.duration_s, limits());
          patch.duration_s = state.draft.duration_s;
        } else if (key === 'custom_points') {
          state.draft = snapIntegerToStep(state.draft, 'n_points', state.draft.n_points, limits());
          patch.n_points = state.draft.n_points;
        }
      }
      onDraftChanged(patch);
    });
  });
  const bindCustomNumber = (id, modeKey, apply, toPatch) => {
    const input = $(id);
    input.addEventListener('change', (event) => {
      if (!state.draft || !state.draft[modeKey]) return;
      state.draft = apply(state.draft, event.target.value, limits());
      onDraftChanged(toPatch(state.draft));
      applyControls({ forceInputs: true });
    });
    input.addEventListener('keydown', (event) => {
      if (event.key === 'Enter') {
        event.preventDefault();
        input.blur();
      }
    });
  };
  bindCustomNumber('distanceCustom', 'custom_distance', withCustomDistance,
    (draft) => ({ dist_km: draft.dist_km }));
  bindCustomNumber('durationCustom', 'custom_duration', withCustomDuration,
    (draft) => ({ duration_s: draft.duration_s }));
  bindCustomNumber('paceCustom', 'custom_pace', withCustomPace,
    (draft) => ({ duration_s: draft.duration_s }));
  bindCustomNumber('pointsCustom', 'custom_points',
    (draft, value, lim) => withIntegerSetting(draft, 'n_points', value, lim),
    (draft) => ({ n_points: draft.n_points }));
  document.querySelectorAll('[data-cadence-mode]').forEach((button) => {
    button.addEventListener('click', () => {
      if (!state.draft) return;
      const mode = button.dataset.cadenceMode === 'constant' ? 'constant' : 'variable';
      if ((state.draft.cadence_mode || 'variable') === mode) return;
      state.draft = { ...state.draft, cadence_mode: mode };
      onDraftChanged({ cadence_mode: mode });
    });
  });
  $('driftSwitch').addEventListener('change', (event) => {
    state.draft = { ...state.draft, drift: event.target.checked };
    onDraftChanged({ drift: state.draft.drift });
  });
  $('quickSwitch').addEventListener('change', (event) => {
    state.draft = { ...state.draft, quick_mode: event.target.checked };
    onDraftChanged({ quick_mode: state.draft.quick_mode });
  });
  $('refreshTask').addEventListener('click', () => {
    if (!state.config || state.planStatus === 'needs_login' || !state.config.passwordConfigured
        || !state.config.username) {
      toast('请先登录学校账号，再同步任务卡', 'info');
      openSettings();
      return;
    }
    $('refreshTask').classList.add('loading');
    if (state.pendingSaves > 0) {
      state.planStatus = 'updating';
      state.wantTaskRefresh = true;
      renderAll();
    } else {
      schedulePlan(0, true);
    }
    window.setTimeout(() => $('refreshTask').classList.remove('loading'), 900);
  });
  $('startButton').addEventListener('click', () => { void handleStart(); });
  bindMapInteractions();
}

async function handleStart() {
  const config = state.config;
  if (!config || state.busy) return;
  if (state.job && state.job.status === 'running') {
    toast('已有任务正在执行，请等待结束', 'info');
    return;
  }
  if (!config.passwordConfigured || !config.username) {
    openSettings();
    return;
  }
  if (state.planStatus === 'needs_login') {
    openSettings();
    return;
  }
  const check = computeEligibility();
  if (check && !check.passed) {
    toast(`检查未通过：${check.reasons[0] || '请调整当前设置'}`, 'error');
    return;
  }
  if (faceRequirementMissing()) {
    toast(faceRequirementIssue(), 'error', 5200);
    handleSidePage('face');
    return;
  }
  if (state.planStatus === 'error') {
    if (state.planErrorCode === 'auth_failed') openSettings();
    else schedulePlan(0, state.planErrorCode === 'network_error');
    return;
  }
  if (state.pendingSaves > 0 || state.planStatus !== 'ready' || !state.plan) {
    return;
  }
  state.busy = true;
  renderStartButton();
  try {
    const data = await apiRequest('/api/run', { method: 'POST', body: { plan_id: state.plan.id } });
    state.job = data.job;
    renderAll();
    toast('已开始执行本轮计划', 'info');
    void poll();
  } catch (error) {
    if (error.code === 'plan_stale' || error.code === 'plan_consumed') {
      toast(error.message, 'info');
      schedulePlan(0, false);
    } else {
      toast(`启动失败：${error.message}`, 'error');
    }
  } finally {
    state.busy = false;
    renderAll();
  }
}

function handleJobFinished(job) {
  if (job.kind === 'replay') {
    if (job.status === 'succeeded') {
      toast(`复现已完成：${job.sourceTitle ? `《${job.sourceTitle}》` : '所选历史成绩'} · ${job.message || '已完成'}`, 'success', 5200);
    } else if (job.status === 'unqualified') {
      toast(`原始轨迹已上传，但本次结果未合格：${job.message || '请查看结果'}`, 'error', 5600);
    } else if (job.status === 'failed') {
      toast(`复现未完成：${job.message || '请查看日志'}`, 'error', 4800);
    }
    renderAll();
    if (state.activePage === 'history') {
      renderReplayState();
      if (job.status === 'succeeded') window.setTimeout(() => { void refreshRemoteHistory({ silent: true }); }, 350);
    }
    schedulePlan(0, false);
    return;
  }
  if (job.status === 'succeeded') {
    toast(`跑步完成：${job.message || '已完成'}`, 'success');
    schedulePlan(0, false);
  } else if (job.status === 'unqualified') {
    toast(`本次跑步未合格：${job.message || '请查看结果'}`, 'error', 5200);
  } else if (job.status === 'failed') {
    toast(`执行未完成：${job.message || '请查看日志'}`, 'error', 4200);
  }
  if (state.activePage === 'history') window.setTimeout(() => { void refreshHistory(); }, 350);
  renderAll();
}

async function poll() {
  window.clearTimeout(state.pollTimer);
  try {
    const data = await apiRequest(`/api/state?after=${state.nextLogIndex}`);
    const wasOnline = state.online;
    state.online = true;
    state.nextLogIndex = data.nextLogIndex || state.nextLogIndex;
    if (data.logs && data.logs.length) appendLogs(data.logs);
    const previous = state.job;
    const next = data.job || null;
    state.job = next;
    updateLogPill();
    if (data.historyStats) state.historyStats = data.historyStats;
    if (data.scheduler) state.schedulerStatus = data.scheduler;
    if (data.batch) {
      const wasBatchRunning = !!(state.batch && state.batch.running);
      state.batch = data.batch;
      if (wasBatchRunning !== !!data.batch.running) {
        renderAccounts();
        if (wasBatchRunning && !data.batch.running) {
          toast('批量队列已结束，请在「批量账号」查看每个账号的结果', data.batch.results.some((item) => item.status === 'failed' || item.status === 'unqualified') ? 'error' : 'success', 5200);
        }
      }
      renderBatchStatus();
    }
    if (state.activePage === 'schedule' && state.schedulerStatus) renderScheduleStatus();
    if (data.loggedIn !== undefined && state.config && data.loggedIn !== state.config.loggedIn) {
      state.config.loggedIn = data.loggedIn;
    }
    const faceCountsChanged = (Number.isInteger(data.faceCount) && data.faceCount !== state.faceCount)
      || (Number.isInteger(data.faceUsableCount) && data.faceUsableCount !== state.faceUsableCount);
    const faceStaleChanged = typeof data.faceEnrollmentStale === 'boolean'
      && data.faceEnrollmentStale !== state.faceEnrollmentStale;
    if (faceCountsChanged || faceStaleChanged) {
      if (Number.isInteger(data.faceCount)) state.faceCount = data.faceCount;
      state.faceUsableCount = Number.isInteger(data.faceUsableCount)
        ? data.faceUsableCount : state.faceCount;
      if (typeof data.faceEnrollmentStale === 'boolean') {
        state.faceEnrollmentStale = data.faceEnrollmentStale;
      }
      renderEligibility();
      if (state.activePage === 'face') {
        if (faceCountsChanged) void loadFaces(false);
        else renderFacePage();
      }
    }
    if (state.activePage === 'history') renderReplayState();
    if (!wasOnline) renderAll();
    else {
      renderStatus();
      renderProgress();
      renderStartButton();
      renderSettingsBadges();
      if (state.plan && state.planStatus === 'ready') {
        updateRunner(state.plan);
        const badge = mapBadge(state.plan);
        $('mapBadge').dataset.mode = badge.mode;
        setOutput('mapBadgeText', badge.text);
      }
    }
    if (next && previous && next.id === previous.id
        && previous.status === 'running' && next.status !== 'running') {
      handleJobFinished(next);
    }
  } catch (_error) {
    if (state.online) {
      state.online = false;
      renderStatus();
    }
  } finally {
    state.pollTimer = window.setTimeout(() => { void poll(); }, 650);
  }
}

/* ── school directory ──────────────────────────────────────────── */
function schoolHost(url) {
  try { return new URL(url).hostname; } catch (_) { return ''; }
}

async function loadSchoolCatalog(force = false) {
  if (state.schoolsLoaded && !force) return;
  state.schoolsLoading = true;
  state.schoolError = '';
  try {
    const data = await apiRequest('/api/schools');
    state.schools = data.schools || [];
    state.schoolsLoaded = true;
  } catch (error) {
    state.schoolError = error.message || '学校目录加载失败';
  } finally {
    state.schoolsLoading = false;
    if ($('schoolPicker').classList.contains('open')) renderSchoolPicker();
  }
}

function renderSchoolPicker() {
  const list = $('schoolList');
  if (state.schoolsLoading) {
    $('schoolCount').textContent = '加载中';
    list.innerHTML = '<div class="school-list-empty">正在加载学校目录…</div>';
    return;
  }
  if (state.schoolError) {
    $('schoolCount').textContent = '加载失败';
    list.innerHTML = '';
    const notice = document.createElement('div');
    notice.className = 'school-list-empty';
    notice.textContent = `学校目录加载失败：${state.schoolError}`;
    list.appendChild(notice);
    return;
  }
  const query = $('schoolSearch').value.trim().toLowerCase();
  const filtered = state.schools.filter((school) => !query
    || school.name.toLowerCase().includes(query)
    || school.id.includes(query));
  $('schoolCount').textContent = query
    ? `${filtered.length} / ${state.schools.length} 所`
    : `${state.schools.length} 所`;
  list.replaceChildren();
  if (!filtered.length) {
    const empty = document.createElement('div');
    empty.className = 'school-list-empty';
    empty.textContent = '没有匹配的学校，试试学校名称或数字 ID';
    list.appendChild(empty);
    return;
  }
  const currentId = state.config ? state.config.schoolId : '';
  for (const school of filtered) {
    const row = document.createElement('button');
    row.type = 'button';
    row.className = 'school-row' + (school.id === currentId ? ' active' : '');
    row.dataset.schoolId = school.id;
    row.setAttribute('role', 'option');
    row.setAttribute('aria-selected', school.id === currentId ? 'true' : 'false');
    const monogram = document.createElement('span');
    monogram.className = 'school-monogram';
    monogram.textContent = school.name.slice(0, 1);
    const main = document.createElement('span');
    main.className = 'school-row-main';
    const strong = document.createElement('strong');
    strong.textContent = school.name;
    const meta = document.createElement('small');
    const host = schoolHost(school.url);
    meta.textContent = `ID ${school.id}${host ? ` · ${host}` : ''}`;
    main.append(strong, meta);
    const tags = document.createElement('span');
    tags.className = 'school-row-tags';
    if (school.privateNetwork) {
      const privateTag = document.createElement('span');
      privateTag.className = 'school-private';
      privateTag.textContent = '内网';
      tags.appendChild(privateTag);
    }
    const check = document.createElement('span');
    check.className = 'school-check';
    const checkIcon = svgElement('svg', {
      viewBox: '0 0 24 24', fill: 'none', stroke: 'currentColor', 'stroke-width': '2.6',
      'stroke-linecap': 'round', 'stroke-linejoin': 'round', 'aria-hidden': 'true',
    });
    checkIcon.appendChild(svgElement('path', { d: 'm5 12.5 4.3 4.3L19 7' }));
    check.appendChild(checkIcon);
    tags.appendChild(check);
    row.append(monogram, main, tags);
    row.addEventListener('click', () => { void selectSchool(school, row); });
    list.appendChild(row);
  }
}

async function openSchoolPicker() {
  if (state.job && state.job.status === 'running') {
    toast('跑步任务执行中不能切换学校', 'info');
    return;
  }
  $('schoolSearch').value = '';
  $('schoolPickerBackdrop').hidden = false;
  $('schoolPicker').classList.add('open');
  $('schoolPicker').setAttribute('aria-hidden', 'false');
  $('settingsSheet').inert = true;
  renderSchoolPicker();
  window.setTimeout(() => $('schoolSearch').focus(), 180);
  if (!state.schoolsLoaded) await loadSchoolCatalog();
}

function closeSchoolPicker({ restoreFocus = true } = {}) {
  const wasOpen = $('schoolPicker').classList.contains('open');
  $('schoolPicker').classList.remove('open');
  $('schoolPicker').setAttribute('aria-hidden', 'true');
  $('settingsSheet').inert = false;
  window.setTimeout(() => {
    if ($('schoolPicker').classList.contains('open')) return;
    $('schoolPickerBackdrop').hidden = true;
    if (wasOpen && restoreFocus && state.activePage === 'settings') $('schoolSelector').focus();
  }, 250);
}

async function selectSchool(school, button) {
  if (state.job && state.job.status === 'running') {
    toast('跑步任务执行中不能切换学校', 'info');
    return;
  }
  button.disabled = true;
  try {
    const data = await apiRequest('/api/school', { method: 'POST', body: { school_id: school.id } });
    state.config = data.config;
    syncSchoolInputs();
    if (data.changed) {
      state.planSequence += 1;
      window.clearTimeout(state.planTimer);
      state.plan = null;
      state.task = null;
      state.renderedPlanId = null;
      state.job = null;
      state.planStatus = 'needs_login';
      state.planError = '';
      state.planErrorCode = '';
      state.forcePasswordEntry = true;
      $('passwordInput').value = '';
      toast(`已切换到「${data.school.name}」，请填写账号密码重新登录`, 'success', 3600);
    } else {
      toast(`当前已是「${data.school.name}」`, 'info');
    }
    closeSchoolPicker({ restoreFocus: false });
    renderAll();
    if (data.changed) {
      window.setTimeout(() => {
        const target = $('usernameInput').value.trim() ? $('passwordInput') : $('usernameInput');
        target.focus();
      }, 200);
    }
  } catch (error) {
    button.disabled = false;
    toast(`切换学校失败：${error.message}`, 'error');
  }
}

async function setGender(gender) {
  const config = state.config;
  if (!config || config.gender === gender) return;
  if (state.job && state.job.status === 'running') {
    toast('跑步任务执行中不能切换达标标准', 'info');
    return;
  }
  const previous = config.gender;
  state.config = { ...config, gender };
  renderAll();
  try {
    const data = await apiRequest('/api/gender', { method: 'POST', body: { gender } });
    state.config = data.config;
    if (state.config.username && state.config.passwordConfigured
        && state.planStatus !== 'needs_login') {
      state.plan = null;
      state.renderedPlanId = null;
      state.planStatus = 'updating';
      renderAll();
      schedulePlan(0, false);
    } else {
      renderAll();
    }
  } catch (error) {
    state.config = { ...state.config, gender: previous };
    renderAll();
    toast(`切换达标标准失败：${error.message}`, 'error');
  }
}

/* ── settings sheet ─────────────────────────────────────────────── */
function populateSettingsForm() {
  const config = state.config;
  if (!config) return;
  $('usernameInput').value = config.username || '';
  $('passwordInput').value = '';
  syncSchoolInputs();
  $('loginError').hidden = true;
  $('loginError').textContent = '';
  renderSettingsBadges();
}

const OVERLAY_IDS = { settings: 'settingsSheet', customroute: 'customRouteSheet', history: 'historySheet', schedule: 'scheduleSheet', accounts: 'accountsSheet', face: 'faceSheet' };
function activatePage(page) {
  state.activePage = page;
  Object.values(OVERLAY_IDS).forEach((id) => {
    $(id).classList.remove('open');
    $(id).setAttribute('aria-hidden', 'true');
  });
  document.querySelectorAll('.side-item[data-page]').forEach((item) => {
    const active = item.dataset.page === page;
    item.classList.toggle('active', active);
    if (active) item.setAttribute('aria-current', 'page');
    else item.removeAttribute('aria-current');
  });
  const main = document.querySelector('main.page');
  if (main) main.inert = page !== 'run' && !!OVERLAY_IDS[page];
  if (page !== 'run' && OVERLAY_IDS[page]) {
    const sheet = $(OVERLAY_IDS[page]);
    sheet.classList.add('open');
    sheet.setAttribute('aria-hidden', 'false');
    const scroll = sheet.querySelector('.workspace-page-scroll, .sheet-scroll');
    if (scroll) scroll.scrollTop = 0;
  } else {
    const main = document.querySelector('main.page');
    if (main) main.scrollTop = 0;
    // 窄屏/平板布局由文档本身滚动；切回“跑步”时同样应回到工作台顶部。
    window.scrollTo({ top: 0, left: 0, behavior: 'instant' });
  }
}

function openSettings() {
  if (state.activePage !== 'settings') state.settingsReturnPage = state.activePage || 'run';
  populateSettingsForm();
  activatePage('settings');
  window.setTimeout(() => $('usernameInput').focus(), 180);
}

function closeSettings() {
  const sheet = $('settingsSheet');
  const restoreFocus = sheet.contains(document.activeElement) || $('schoolPicker').contains(document.activeElement);
  closeSchoolPicker();
  const back = state.settingsReturnPage && state.settingsReturnPage !== 'settings'
    ? state.settingsReturnPage : 'run';
  state.settingsReturnPage = 'run';
  activatePage(back);
  if (restoreFocus) {
    window.requestAnimationFrame(() => {
      const target = back === 'run' ? $('openSettings') : document.querySelector(`.side-item[data-page="${back}"]`);
      if (target) target.focus();
    });
  }
  if (back === 'customroute') {
    resetCustomDesign();
    renderCustomRoutePage();
    void ensureCustomMap();
  } else if (back === 'history') {
    renderReplayState();
  }
}

async function saveAndLogin() {
  const button = $('saveLoginButton');
  const errorBox = $('loginError');
  errorBox.hidden = true;
  const payload = {
    username: $('usernameInput').value.trim(),
    password: $('passwordInput').value,
    school_id: $('schoolIdInput').value.trim(),
    school_name: $('schoolNameInput').value.trim(),
    school_url: $('schoolUrlInput').value.trim(),
  };
  if (!payload.username) {
    errorBox.textContent = '请输入学号或账号';
    errorBox.hidden = false;
    return;
  }
  if (state.forcePasswordEntry && !payload.password) {
    errorBox.textContent = '已切换学校，请输入该学校账号对应的密码';
    errorBox.hidden = false;
    return;
  }
  if (!payload.school_url) {
    errorBox.textContent = '请输入学校接口地址';
    errorBox.hidden = false;
    return;
  }
  button.disabled = true;
  button.classList.add('loading');
  $('saveLoginLabel').textContent = '正在验证并登录…';
  try {
    const data = await apiRequest('/api/login', { method: 'POST', body: payload });
    state.config = data.config;
    state.plan = null;
    state.task = null;
    state.renderedPlanId = null;
    state.planStatus = 'updating';
    state.planError = '';
    state.planErrorCode = '';
    state.forcePasswordEntry = false;
    $('passwordInput').value = '';
    closeSettings();
    toast('保存成功，已登录学校账号', 'success');
    renderAll();
    schedulePlan(0, true);
  } catch (error) {
    errorBox.textContent = error.message || '登录失败，请检查账号与学校设置';
    errorBox.hidden = false;
  } finally {
    button.disabled = false;
    button.classList.remove('loading');
    $('saveLoginLabel').textContent = '保存并登录';
  }
}

async function randomizeDevice() {
  const button = $('randomDeviceButton');
  button.disabled = true;
  try {
    const data = await apiRequest('/api/device/random', { method: 'POST', body: {} });
    state.config = data.config;
    state.plan = null;
    state.renderedPlanId = null;
    renderSettingsBadges();
    toast(`已切换为 ${data.device.name}`, 'success');
    if (state.planStatus !== 'needs_login'
        && state.config.username && state.config.passwordConfigured) schedulePlan(0, false);
    else renderAll();
  } catch (error) {
    toast(`更换设备失败：${error.message}`, 'error');
  } finally {
    button.disabled = false;
  }
}

async function toggleAutoDevice() {
  const input = $('autoDeviceSwitch');
  const enabled = input.checked;
  try {
    const data = await apiRequest('/api/device/auto', { method: 'POST', body: { enabled } });
    state.config = data.config;
    state.plan = null;
    state.renderedPlanId = null;
    renderSettingsBadges();
    toast(enabled ? '已开启每轮开始前自动更换设备' : '已改为手动选择设备', 'info');
    if (state.planStatus !== 'needs_login'
        && state.config.username && state.config.passwordConfigured) schedulePlan(0, false);
    else renderAll();
  } catch (error) {
    input.checked = !enabled;
    toast(`更新设备策略失败：${error.message}`, 'error');
  }
}

async function setRouteSource(source) {
  if (!state.config || state.config.routeSource === source) return;
  if (state.job && state.job.status === 'running') {
    toast('任务执行中不能切换路线来源', 'info');
    return;
  }
  if (source === 'amap' && !state.config.amapKeyConfigured) {
    toast('请先在「定制路线」里填写高德 Web 服务 Key', 'info');
    openCustomRoutePage();
    window.setTimeout(() => $('amapKeyInput').focus(), 220);
    return;
  }
  try {
    const data = await apiRequest('/api/route/source', { method: 'POST', body: { source } });
    state.config = data.config;
    state.draft = clone(data.config.run);
    if (source === 'amap' && data.plan) {
      state.plan = data.plan;
      state.task = data.plan.task;
      state.renderedPlanId = null;
      state.planStatus = 'ready';
      state.planError = '';
      setSync('ready', '高德路线已就绪');
      applyControls();
      renderAll();
      toast('已切换为高德步行路线', 'success');
    } else {
      state.plan = null;
      state.task = null;
      state.renderedPlanId = null;
      state.planStatus = 'updating';
      applyControls();
      renderAll();
      setSync('saving', '切换路线来源');
      schedulePlan(0, false);
    }
  } catch (error) {
    renderAll();
    toast(`切换路线来源失败：${error.message}`, 'error', 4200);
  }
}

async function saveAmapKey(clear = false) {
  const input = $('amapKeyInput');
  const secretInput = $('amapSecretInput');
  const key = clear ? '' : input.value.trim();
  const secret = clear ? '' : secretInput.value.trim();
  const payload = clear ? { key: '', secret: '' } : {};
  if (!clear) {
    if (key) payload.key = key;
    if (secret) payload.secret = secret;
    if (!key && !secret) { toast('请输入新的高德 Key 或安全密钥；清空请用「清除高德凭据」', 'info'); return; }
  }
  try {
    const data = await apiRequest('/api/amap/key', { method: 'POST', body: payload });
    state.config = data.config;
    input.value = '';
    secretInput.value = '';
    renderSettingsBadges();
    const onCustomPage = state.activePage === 'customroute';
    if (clear) {
      clearCustomMapState();
      toast('已清除高德 Key 与安全密钥', 'success');
      if (state.config.routeSource === 'amap') {
        await setRouteSource('local');
      }
      resetCustomDesign();
      if (onCustomPage) renderCustomRoutePage();
      else renderAll();
      return;
    }
    toast('高德凭据已保存在定制路线里，正在加载高德地图', 'success', 3600);
    if (onCustomPage) {
      renderCustomRoutePage();
      void ensureCustomMap(true);
    }
    if (state.config.username && state.config.passwordConfigured && state.planStatus === 'ready') {
      state.plan = null;
      state.renderedPlanId = null;
      state.planStatus = 'updating';
      renderAll();
      schedulePlan(0, false);
    }
  } catch (error) {
    toast(`保存高德 Key 失败：${error.message}`, 'error');
  }
}

/* ── custom route page: local/Amap map + click waypoints ───────── */
const CUSTOM_ROUTE_MIN_POINTS = 2;

function customRouteTask() {
  return state.task || (state.plan && state.plan.task) || null;
}

function customRouteFingerprint(task) {
  const config = state.config || {};
  const checkpoints = ((task && task.checkpoints) || []).map((point) => `${point.lon},${point.lat}`).join('|');
  return `${config.amapKeyConfigured ? '1' : '0'}:${config.amapSecretConfigured ? '1' : '0'}:${task ? task.id : '-'}:${checkpoints}`;
}

function resetCustomDesign() {
  const config = state.config || {};
  const stored = Array.isArray(config.customRoutePoints) ? config.customRoutePoints : [];
  state.customDesign = {
    source: config.routeSource === 'amap' ? 'amap' : 'local',
    waypoints: stored
      .map((point) => ({ lon: Number(point.lon), lat: Number(point.lat) }))
      .filter((point) => Number.isFinite(point.lon) && Number.isFinite(point.lat)),
    includeCheckpoints: config.customRouteIncludeCheckpoints === true,
    dirty: false,
  };
  state.customError = '';
}

function markCustomDirty() {
  const config = state.config || {};
  const savedSource = config.routeSource === 'amap' ? 'amap' : 'local';
  const savedInclude = config.customRouteIncludeCheckpoints === true;
  const saved = (config.routeSource === 'amap' || config.routeSource === 'local')
    && Array.isArray(config.customRoutePoints)
    ? config.customRoutePoints.map((point) => [Number(point.lon).toFixed(6), Number(point.lat).toFixed(6)])
    : [];
  const current = state.customDesign.waypoints.map((point) => [point.lon.toFixed(6), point.lat.toFixed(6)]);
  state.customDesign.dirty = JSON.stringify(current) !== JSON.stringify(saved)
    || state.customDesign.source !== savedSource
    || !!state.customDesign.includeCheckpoints !== savedInclude;
}

function mapErrorMessage() {
  return state.customMap.error || '高德地图暂不可用';
}

function clearCustomMapState() {
  state.customMapRequest += 1;
  Object.assign(state.customMap, {
    image: '', center: null, zoom: 17, width: 800, height: 600,
    loading: false, error: '', fingerprint: '',
  });
}

async function ensureCustomMap(force = false) {
  if (!state.config) return;
  const config = state.config;
  const map = state.customMap;
  if (!config.amapKeyConfigured) {
    clearCustomMapState();
    if (state.activePage === 'customroute') renderCustomRoutePage();
    return;
  }
  const fingerprint = customRouteFingerprint(customRouteTask());
  if (!force && map.image && map.center && !map.error && map.fingerprint === fingerprint) return;
  const request = ++state.customMapRequest;
  map.loading = true;
  map.error = '';
  if (state.activePage === 'customroute') renderCustomRoutePage();
  try {
    const data = await apiRequest('/api/amap/map', { method: 'POST', body: { zoom: 17 } });
    if (request !== state.customMapRequest) return;
    Object.assign(map, {
      image: data.image, center: data.center, zoom: data.zoom,
      width: data.width, height: data.height, loading: false, error: '', fingerprint,
    });
  } catch (error) {
    if (request !== state.customMapRequest) return;
    Object.assign(map, {
      image: '', center: null, loading: false, fingerprint: '',
      error: error.message || '高德地图加载失败',
    });
    if (state.activePage === 'customroute') {
      if (state.customDesign && state.customDesign.source === 'local') {
        toast(`静态底图暂不可用，已切换为离线坐标示意：${map.error}`, 'info', 4800);
      } else {
        toast(`高德地图加载失败：${map.error}`, 'error', 4800);
      }
    }
  }
  if (state.activePage === 'customroute') renderCustomRoutePage();
}

function customMapReady() {
  const map = state.customMap;
  return !!(map.image && map.center && !map.loading && !map.error);
}

function localMapView(task) {
  const checkpoints = (task && task.checkpoints) || [];
  if (!checkpoints.length) return null;
  const lon = checkpoints.reduce((sum, point) => sum + Number(point.lon), 0) / checkpoints.length;
  const lat = checkpoints.reduce((sum, point) => sum + Number(point.lat), 0) / checkpoints.length;
  return { center: { lon, lat }, zoom: 17, width: 800, height: 600 };
}

function customMapPixel(point, view = state.customMap) {
  return lngLatToMapPixel(Number(point.lon), Number(point.lat), view.center,
    view.zoom, view.width, view.height);
}

function previewRequiredIndices(count, marks) {
  const preferred = [0, 1, 2, 3, 5].filter((index) => index < count);
  for (let index = 0; index < count && preferred.length < count; index += 1) {
    if (!preferred.includes(index)) preferred.push(index);
  }
  return new Set(preferred.slice(0, Math.max(0, Number(marks) || 0)));
}

function renderCustomRouteOverlay(task, plan, design, view) {
  const svg = $('customRouteSvg');
  svg.replaceChildren();
  if (!view || !view.center) return;
  const config = state.config;
  const map = view;
  svg.setAttribute('viewBox', `0 0 ${map.width} ${map.height}`);
  const appliedPoints = (config.routeSource === 'amap' || config.routeSource === 'local')
    && Array.isArray(config.customRoutePoints)
    ? config.customRoutePoints : [];
  const appliedRouteVisible = appliedPoints.length >= 2 && plan && Array.isArray(plan.points) && plan.points.length > 1;
  if (appliedRouteVisible) {
    const d = plan.points.map((point, index) => {
      const [x, y] = customMapPixel(point, view);
      return `${index ? 'L' : 'M'}${x} ${y}`;
    }).join(' ');
    svg.appendChild(svgElement('path', { d, class: `custom-map-route-shadow${design.dirty ? ' stale' : ''}` }));
    svg.appendChild(svgElement('path', {
      d, class: `custom-map-route${design.dirty ? ' stale' : ''}`,
    }));
  }
  const checkpoints = (task && task.checkpoints) || [];
  const marks = (plan && plan.settings && plan.settings.marks) || config.run.marks;
  // 系统默认或显式开启“自动补齐”时才把任务点标成必踩；纯自定义模式仅作橙色参考。
  const enforceCheckpoints = !!design.includeCheckpoints
    || (config.routeSource === 'system' && !design.dirty);
  const required = enforceCheckpoints ? previewRequiredIndices(checkpoints.length, marks) : new Set();
  checkpoints.forEach((checkpoint, index) => {
    const [x, y] = customMapPixel(checkpoint, view);
    const isRequired = required.has(index);
    const group = svgElement('g', { class: `custom-task-marker${isRequired ? ' required' : ''}` });
    group.appendChild(svgElement('circle', { cx: x, cy: y, r: isRequired ? 11 : 6, class: 'custom-task-ring' }));
    group.appendChild(svgElement('circle', { cx: x, cy: y, r: isRequired ? 6 : 3, class: 'custom-task-dot' }));
    if (isRequired) {
      const text = svgElement('text', { x, y: y + 0.5, class: 'custom-map-label' });
      text.textContent = String(index + 1);
      group.appendChild(text);
    }
    const title = svgElement('title');
    title.textContent = `任务打卡点 ${index + 1}${isRequired
      ? '（必踩，已吸附到最近途经点）'
      : (enforceCheckpoints ? '' : '（仅作参考，不强制经过）')}`;
    group.appendChild(title);
    svg.appendChild(group);
  });
  const waypoints = design.waypoints || [];
  if (waypoints.length >= 2) {
    const pixels = waypoints.map((point) => customMapPixel(point, view));
    const d = `${pixels.map(([x, y], index) => `${index ? 'L' : 'M'}${x} ${y}`).join(' ')} L${pixels[0][0]} ${pixels[0][1]}`;
    svg.appendChild(svgElement('path', { d, class: 'custom-draft-path' }));
  }
  waypoints.forEach((point, index) => {
    const [x, y] = customMapPixel(point, view);
    const group = svgElement('g', { class: 'custom-waypoint-marker' });
    group.appendChild(svgElement('circle', { cx: x, cy: y, r: 13, class: 'custom-waypoint-ring' }));
    const text = svgElement('text', { x, y: y + 0.5, class: 'custom-map-label' });
    text.textContent = String(index + 1);
    group.appendChild(text);
    const title = svgElement('title');
    title.textContent = `自定义途经点 ${index + 1}：${point.lon.toFixed(6)}, ${point.lat.toFixed(6)}`;
    group.appendChild(title);
    svg.appendChild(group);
  });
}

function renderCustomRoutePage() {
  if (!state.config) return;
  if (!state.customDesign) resetCustomDesign();
  renderSettingsBadges();
  const config = state.config;
  const design = state.customDesign;
  const task = customRouteTask();
  const map = state.customMap;
  const running = !!(state.job && state.job.status === 'running');
  const busy = running || state.customSaving || state.customResetting;
  const localMode = design.source !== 'amap';
  const localView = localMapView(task);
  const localBasemapReady = localMode && !!localView && !!config.amapKeyConfigured && customMapReady();
  const savedSource = config.routeSource === 'amap' ? 'amap' : 'local';
  const hasSavedRoute = (config.routeSource === 'local' || config.routeSource === 'amap')
    && Array.isArray(config.customRoutePoints) && config.customRoutePoints.length >= 2;
  const savedPoints = hasSavedRoute ? config.customRoutePoints : [];
  const applied = !design.dirty && hasSavedRoute && config.routeSource === design.source;
  const defaultActive = config.routeSource === 'system' && !design.dirty;
  const actionIdle = localMode ? '生成并应用本地路线' : '生成并应用高德路线';
  const actionBusy = localMode ? '正在本地生成路线…' : '正在按高德步行规划…';
  const includeCheckpoints = !!design.includeCheckpoints;
  const includeSwitch = $('customIncludeCheckpoints');
  includeSwitch.checked = includeCheckpoints;
  includeSwitch.disabled = busy;
  $('customCheckpointPolicy').classList.toggle('enabled', includeCheckpoints);
  $('customCheckpointPolicyHint').textContent = includeCheckpoints
    ? '已开启：把离任务点最近的已选途经点吸附到任务点，尽量保持你画出的形状；途经点不足时才会在最近路段补入任务点。'
    : (defaultActive
      ? '已手动关闭：当前仍是系统默认路线；应用自定义路线后只按你添加的途经点闭合，不追加、不吸附任务打卡点，可能影响合格判定。'
      : '已手动关闭：只按你添加的途经点闭合，不追加、不吸附任务打卡点，可能影响学校对合格的判定。');
  $('customLegendTaskLabel').textContent = includeCheckpoints || defaultActive
    ? '任务必踩点' : '任务打卡点（参考）';
  $('customLegendWayLabel').textContent = applied && includeCheckpoints
    ? '原途经点 · 已吸附' : '自定义途经点';

  document.querySelectorAll('#customRouteSource [data-custom-source]').forEach((button) => {
    const active = button.dataset.customSource === design.source;
    button.classList.toggle('active', active);
    button.setAttribute('aria-pressed', active ? 'true' : 'false');
    button.disabled = busy;
  });
  $('customAmapCredentials').hidden = localMode;
  $('customLocalBlock').hidden = !localMode;
  $('customMapTitle').textContent = localMode
    ? (localBasemapReady ? '本地坐标地图选点 · 静态底图'
      : (config.amapKeyConfigured && map.loading ? '本地坐标地图选点 · 正在加载底图' : '本地坐标地图选点 · 离线示意'))
    : '高德真实路网地图选点';
  if (localMode) {
    let localNote;
    if (!config.amapKeyConfigured) {
      localNote = '未配置高德 Key：右侧使用内置离线坐标示意，不请求任何外部地图接口。直接点击地图添加途经点，默认严格按点击顺序连接并闭合回首点；路线由本地几何计算，不保证贴合真实道路。';
    } else if (localBasemapReady) {
      localNote = '已加载高德静态地图作为选点底图，方便对照真实街区。底图请求会消耗少量静态地图额度；路线仍由本地几何计算，不保证贴合真实道路。直接点击地图添加途经点。';
    } else if (map.loading) {
      localNote = '正在加载高德静态底图，期间先显示离线坐标示意，仍可直接点击地图添加途经点；路线始终由本地几何计算。';
    } else if (map.error) {
      localNote = `高德静态底图暂不可用（${map.error}），当前使用离线坐标示意。本地选点与路线计算不受影响。`;
    } else {
      localNote = '已配置高德 Web 服务 Key，将自动加载真实静态地图作为选点底图；底图请求会消耗少量静态地图额度，路线仍由本地几何计算。';
    }
    $('customLocalDescription').textContent = localNote;
  }
  $('customLegendRouteText').textContent = localMode ? '本地规划路线' : '高德步行路线';
  $('customMapFootHint').textContent = localMode
    ? (config.amapKeyConfigured
      ? '点击地图空白处添加一个途经点；数量不限，可随时移除或撤销。路线由本地几何计算，不保证贴合真实道路；已配置 Key 时仅静态底图会请求高德服务。'
      : '点击地图空白处添加一个途经点；数量不限，可随时移除或撤销。未配置 Key 时完全离线计算，不请求任何高德接口；轨迹为本地几何路线，不保证贴合真实道路。')
    : '点击地图空白处添加一个途经点；数量不限，但点越多首次生成高德路线时逐段消耗的步行规划调用越多。相同路段会复用缓存，失败时保留原路线与旧计划。';
  $('customMapFootHint').textContent += includeCheckpoints
    ? ' 当前已开启任务点就近吸附，生成时会把最近的已选途经点吸附到任务点。'
    : ' 当前为纯自定义：只使用你添加的途经点并闭合回首点。';

  const appliedBadge = $('customRouteAppliedBadge');
  appliedBadge.textContent = design.dirty ? '有未应用的修改'
    : (defaultActive ? '系统默认生效中'
      : (applied ? `已应用 · ${savedPoints.length} 个自定义点` : '等待选点'));
  appliedBadge.classList.toggle('neutral', !applied && !design.dirty);

  const waypoints = design.waypoints || [];
  $('customPointCount').textContent = `${waypoints.length} 个点`;
  $('customPointHint').textContent = design.dirty
    ? `有未应用的修改，点击左侧「${actionIdle}」后才会替换跑步页计划。`
    : (localMode ? '直接点击右侧本地坐标地图添加，按点击顺序本地计算并自动闭合；途经点数量不限。'
      : '直接点击右侧高德地图添加，按点击顺序连接并自动闭合；途经点数量不限，但点越多首次高德调用越多。');
  const list = $('customWaypointList');
  if (!waypoints.length) {
    list.innerHTML = localMode
      ? '<div class="custom-waypoint-empty">还没有自定义途经点。直接点击右侧地图空白处添加，不需要高德 Key。</div>'
      : '<div class="custom-waypoint-empty">还没有自定义途经点。保存高德凭据并等待右侧地图显示后，直接点击地图空白处添加。</div>';
  } else {
    list.innerHTML = waypoints.map((point, index) => `<div class="custom-waypoint-row" data-waypoint-index="${index}">
      <span class="custom-waypoint-no">${index + 1}</span>
      <div><strong>途经点 ${index + 1}</strong><small>${point.lon.toFixed(6)}, ${point.lat.toFixed(6)}</small></div>
      <button class="mini-btn" type="button" data-custom-remove="${index}" ${busy ? 'disabled' : ''}>移除</button>
    </div>`).join('');
    list.querySelectorAll('[data-custom-remove]').forEach((button) => {
      button.addEventListener('click', () => removeCustomWaypoint(Number(button.dataset.customRemove)));
    });
  }
  $('customUndoPoint').disabled = busy || !waypoints.length;
  $('customClearPoints').disabled = busy || !waypoints.length;
  const saveButton = $('saveCustomRoute');
  saveButton.disabled = busy || !task || waypoints.length < CUSTOM_ROUTE_MIN_POINTS
    || (!localMode && !config.amapKeyConfigured);
  saveButton.textContent = state.customSaving ? actionBusy : actionIdle;
  const resetButton = $('resetCustomRoute');
  resetButton.disabled = busy || defaultActive;
  resetButton.textContent = state.customResetting ? '正在恢复默认…' : '恢复默认路线';
  resetButton.title = defaultActive ? '当前已是系统默认路线' : '清空自定义途经点并切回系统默认自动路线';
  $('customRouteError').hidden = !state.customError;
  $('customRouteError').textContent = state.customError || '';

  const mapWindow = $('customPreviewMap');
  const image = $('customAmapImage');
  const empty = $('customPreviewEmpty');
  const emptyTitle = empty.querySelector('strong');
  const emptyCopy = empty.querySelector('span');
  mapWindow.dataset.source = design.source;
  if (localMode && localView) {
    mapWindow.dataset.state = 'ready';
    mapWindow.dataset.basemap = localBasemapReady ? 'amap' : (config.amapKeyConfigured && map.loading ? 'loading' : 'schematic');
    if (localBasemapReady) {
      image.hidden = false;
      if (image.getAttribute('src') !== map.image) image.src = map.image;
    } else {
      image.hidden = true;
      image.src = EMPTY_IMAGE_SRC;
    }
    empty.hidden = true;
    renderCustomRouteOverlay(task, state.plan, design, localView);
  } else if (!localMode && customMapReady()) {
    mapWindow.dataset.state = 'ready';
    mapWindow.dataset.basemap = 'amap';
    image.hidden = false;
    if (image.getAttribute('src') !== map.image) image.src = map.image;
    empty.hidden = true;
    renderCustomRouteOverlay(task, state.plan, design, map);
  } else {
    mapWindow.dataset.state = localMode ? 'empty' : (map.loading ? 'loading' : (map.error ? 'error' : 'empty'));
    mapWindow.dataset.basemap = 'schematic';
    image.hidden = true;
    image.src = EMPTY_IMAGE_SRC;
    $('customRouteSvg').replaceChildren();
    empty.hidden = false;
    if (localMode) {
      emptyTitle.textContent = '等待任务卡';
      emptyCopy.textContent = '请先登录并同步任务卡；同步后这里会显示本地坐标地图，可以直接点击添加点。';
    } else if (map.loading) {
      emptyTitle.textContent = '正在加载高德地图';
      emptyCopy.textContent = '正在按本机保存的高德 Web 服务 Key 获取静态地图…';
    } else if (map.error) {
      emptyTitle.textContent = '高德地图加载失败';
      emptyCopy.textContent = mapErrorMessage();
    } else if (!config.amapKeyConfigured) {
      emptyTitle.textContent = '等待填写高德凭据';
      emptyCopy.textContent = '在左侧填写并保存高德 Web 服务 Key 后，这里会显示高德地图并可以点击添加点。';
    } else {
      emptyTitle.textContent = '等待加载高德地图';
      emptyCopy.textContent = '保存高德凭据后会自动加载地图。';
    }
  }

  const badge = $('customPlanBadge');
  if (localMode && !localView) {
    badge.textContent = '等待任务卡';
    badge.classList.add('neutral');
  } else if (!localMode && !customMapReady()) {
    badge.textContent = map.loading ? '地图加载中' : (map.error ? '地图加载失败' : '地图未加载');
    badge.classList.add('neutral');
  } else if (design.dirty) {
    badge.textContent = '有未应用修改';
    badge.classList.remove('neutral');
  } else if (applied) {
    badge.textContent = `已应用 · ${savedPoints.length} 个自定义点`;
    badge.classList.remove('neutral');
  } else if (defaultActive) {
    badge.textContent = '系统默认生效中';
    badge.classList.add('neutral');
  } else {
    badge.textContent = '点击地图添加点';
    badge.classList.remove('neutral');
  }

  const summary = $('customPreviewSummary');
  const previewReady = localMode ? !!localView : customMapReady();
  if (design.dirty) {
    summary.innerHTML = `<div class="custom-preview-pending"><strong>途经点尚未应用</strong><span>当前已选 ${waypoints.length} 个途经点${hasSavedRoute && previewReady ? `，地图上的实线仍是上次已应用的${savedSource === 'local' ? '本地' : '高德'}路线` : ''}；点击左侧「${actionIdle}」后才会替换跑步页计划。</span></div>`;
  } else if ((applied || defaultActive) && state.plan && Array.isArray(state.plan.points)) {
    const plan = state.plan;
    const enforced = plan.checkpointPolicy
      ? plan.checkpointPolicy !== 'free'
      : (defaultActive || config.customRouteIncludeCheckpoints === true);
    const required = (plan.requiredCheckpoints || []).map((index) => `第 ${index + 1} 点`).join('、') || '--';
    const appliedModeText = defaultActive
      ? '系统默认路线 · 自动选点'
      : `${localMode ? '免费本地规划' : '高德地图选点'} · ${savedPoints.length} 个自定义途经点 · ${config.customRouteIncludeCheckpoints ? '自动补齐任务点' : '纯自定义'}`;
    const checkpointSummary = defaultActive
      ? `${required}（系统默认自动接入）`
      : (enforced
      ? `${required}（已吸附到最近途经点）`
        : '不强制经过（仅作参考）');
    const policyWarning = enforced ? '' : `
      <div class="custom-policy-note">
        <strong>当前是纯自定义路线</strong>
        <span>只按你的途经点顺序闭合，任务打卡点不会自动插入；提交时也不会把任务点标成已打卡，是否合格以学校服务端为准。需要兼顾时，可开启「自动补齐任务打卡点」后重新应用。</span>
      </div>`;
    summary.innerHTML = `
      <div class="custom-preview-stats">
        <div><small>距离</small><strong>${Number(plan.settings.dist_km).toFixed(1)} km</strong></div>
        <div><small>时长</small><strong>${formatDuration(plan.settings.duration_s)}</strong></div>
        <div><small>平均配速</small><strong>${Number(plan.settings.pace).toFixed(2)}</strong></div>
        <div><small>轨迹点</small><strong>${plan.totalPoints}</strong></div>
      </div>
      <div class="custom-preview-line"><small>已应用路线</small><strong>${appliedModeText}</strong></div>
      <div class="custom-preview-line"><small>任务打卡点</small><strong>${checkpointSummary}</strong></div>
      ${policyWarning}`;
  } else {
    summary.innerHTML = defaultActive
      ? '<p class="field-hint">当前使用系统默认路线，无需自定义途经点。直接点击右侧地图添加至少 2 个点并应用后，才会切换为自定义路线。</p>'
      : localMode
      ? '<p class="field-hint">还没有应用本地路线。直接在右侧地图上至少点击 2 个点，然后点击左侧「生成并应用本地路线」；全程免费，不需要高德 Key。</p>'
      : '<p class="field-hint">还没有应用自定义高德路线。保存凭据并在地图上至少点击 2 个点，然后点击左侧「生成并应用高德路线」。</p>';
  }
}

function openCustomRoutePage() {
  resetCustomDesign();
  activatePage('customroute');
  renderSettingsBadges();
  renderCustomRoutePage();
  if (state.config && state.config.amapKeyConfigured) void ensureCustomMap();
}

function addCustomWaypoint(event) {
  const design = state.customDesign;
  const config = state.config;
  if (!design || !config || state.activePage !== 'customroute' || state.customSaving || state.customResetting
      || (state.job && state.job.status === 'running')) return;
  let view;
  if (design.source === 'amap') {
    if (!config.amapKeyConfigured) {
      toast('请先在左侧填写并保存高德 Web 服务 Key，等待地图显示后再点击添加点', 'info', 4200);
      return;
    }
    if (!customMapReady()) {
      toast('高德地图还没有加载成功，请先检查高德凭据或稍后重试', 'info', 3600);
      return;
    }
    view = state.customMap;
  } else {
    view = localMapView(customRouteTask());
    if (!view) {
      toast('请先登录并同步任务卡，再在本地地图上选点', 'info', 4200);
      return;
    }
  }
  const rect = $('customPreviewMap').getBoundingClientRect();
  if (!rect.width || !rect.height) return;
  const x = ((event.clientX - rect.left) / rect.width) * view.width;
  const y = ((event.clientY - rect.top) / rect.height) * view.height;
  if (x < 0 || y < 0 || x > view.width || y > view.height) return;
  const point = mapPixelToLngLat(x, y, view.center, view.zoom, view.width, view.height);
  if (!Number.isFinite(point.lon) || !Number.isFinite(point.lat)) return;
  if (design.waypoints.some((item) => item.lon.toFixed(6) === point.lon.toFixed(6)
      && item.lat.toFixed(6) === point.lat.toFixed(6))) {
    toast('这个位置已经添加过了，换一个位置试试', 'info');
    return;
  }
  design.waypoints.push(point);
  markCustomDirty();
  state.customError = '';
  renderCustomRoutePage();
}

function removeCustomWaypoint(index) {
  const design = state.customDesign;
  if (!design || state.customSaving || state.customResetting || (state.job && state.job.status === 'running')) return;
  if (!Number.isInteger(index) || index < 0 || index >= design.waypoints.length) return;
  design.waypoints.splice(index, 1);
  markCustomDirty();
  state.customError = '';
  renderCustomRoutePage();
}

function undoCustomWaypoint() {
  const design = state.customDesign;
  if (!design || !design.waypoints.length || state.customSaving || state.customResetting
      || (state.job && state.job.status === 'running')) return;
  design.waypoints.pop();
  markCustomDirty();
  state.customError = '';
  renderCustomRoutePage();
}

function clearCustomWaypoints() {
  const design = state.customDesign;
  if (!design || !design.waypoints.length || state.customSaving || state.customResetting
      || (state.job && state.job.status === 'running')) return;
  design.waypoints = [];
  markCustomDirty();
  state.customError = '';
  renderCustomRoutePage();
}

async function applyCustomRoute() {
  const design = state.customDesign;
  const config = state.config;
  const task = customRouteTask();
  if (!design || !config || !task || state.customSaving || state.customResetting) return;
  if (state.job && state.job.status === 'running') {
    toast('有任务正在执行，请等待结束后再修改路线', 'info');
    return;
  }
  const source = design.source === 'amap' ? 'amap' : 'local';
  const includeTaskCheckpoints = !!design.includeCheckpoints;
  if (source === 'amap' && !config.amapKeyConfigured) {
    toast('请先在左侧填写并保存高德 Web 服务 Key', 'info', 4200);
    return;
  }
  const waypoints = design.waypoints.map((point) => ({
    lon: Number(point.lon.toFixed(6)), lat: Number(point.lat.toFixed(6)),
  }));
  if (waypoints.length < CUSTOM_ROUTE_MIN_POINTS) {
    toast('请在地图上至少添加 2 个途经点', 'info');
    return;
  }
  state.customSaving = true;
  state.customError = '';
  renderCustomRoutePage();
  try {
    const data = await apiRequest('/api/custom-route', {
      method: 'POST',
      body: { source, waypoints, include_task_checkpoints: includeTaskCheckpoints },
    });
    state.config = data.config;
    state.draft = clone(data.config.run);
    state.plan = data.plan;
    state.task = data.plan.task;
    state.renderedPlanId = null;
    state.planStatus = 'ready';
    state.planError = '';
    state.planErrorCode = '';
    setSync('ready', source === 'local' ? '本地路线已应用' : '高德路线已应用');
    resetCustomDesign();
    applyControls();
    renderAll();
    const policyNote = includeTaskCheckpoints
      ? '任务点已就近吸附到最近途经点'
      : '纯自定义闭合，不强制打卡';
    toast(source === 'local'
      ? `已应用本地路线：${waypoints.length} 个点，${policyNote}；路线由本地计算`
      : `已应用高德路线：${waypoints.length} 个点，${policyNote}`, 'success', 3800);
  } catch (error) {
    const label = source === 'local' ? '本地' : '高德';
    state.customError = error.message || `生成${label}路线失败`;
    toast(`生成${label}路线失败：${state.customError}`, 'error', 5000);
  } finally {
    state.customSaving = false;
    if (state.activePage === 'customroute') renderCustomRoutePage();
    else renderRouteManaged();
  }
}

async function resetCustomRouteToDefault() {
  const config = state.config;
  const design = state.customDesign;
  if (!config || !design || state.customSaving || state.customResetting) return;
  if (state.job && state.job.status === 'running') {
    toast('有任务正在执行，请等待结束后再恢复默认路线', 'info');
    return;
  }
  // 当前已是系统默认路线：只需丢弃尚未应用的本地/高德草稿，不触碰已生效计划。
  if (config.routeSource === 'system') {
    resetCustomDesign();
    state.customError = '';
    renderAll();
    toast('已恢复默认路线：未应用的自定义途经点草稿已清除', 'success', 3800);
    return;
  }
  state.customResetting = true;
  state.customError = '';
  if (state.activePage === 'customroute') renderCustomRoutePage();
  try {
    const data = await apiRequest('/api/route/source', { method: 'POST', body: { source: 'system' } });
    state.config = data.config;
    state.draft = clone(data.config.run);
    state.plan = null;
    state.task = null;
    state.renderedPlanId = null;
    state.planStatus = 'updating';
    state.planError = '';
    state.planErrorCode = '';
    setSync('saving', '正在恢复默认路线');
    resetCustomDesign();
    applyControls();
    state.customResetting = false;
    renderAll();
    schedulePlan(0, false);
    toast('已恢复系统默认路线：自定义途经点已清空，正在生成默认计划', 'success', 4200);
  } catch (error) {
    state.customError = error.message || '恢复默认路线失败';
    toast(`恢复默认路线失败：${state.customError}`, 'error', 5000);
  } finally {
    state.customResetting = false;
    if (state.activePage === 'customroute') renderCustomRoutePage();
    else renderRouteManaged();
  }
}
/* ── history page ──────────────────────────────────────────────── */
function recordResult(record) {
  if (record.status === 'succeeded' && record.qualified === true) return { text: '合格', tone: 'good' };
  if (record.status === 'unqualified' || record.qualified === false) return { text: '不合格', tone: 'bad' };
  if (record.status === 'failed') return { text: '执行失败', tone: 'muted' };
  if (record.status === 'succeeded') return { text: '已完成', tone: 'warn' };
  return { text: record.status || '--', tone: 'muted' };
}

async function refreshHistory() {
  try {
    const data = await apiRequest('/api/history?limit=100');
    state.historyRecords = data.records || [];
    state.historyStats = data.stats || null;
    const ids = new Set(state.historyRecords.map((item) => item.id));
    state.selectedHistory = new Set([...state.selectedHistory].filter((id) => ids.has(id)));
    renderLocalHistory();
  } catch (error) {
    toast(`加载历史记录失败：${error.message}`, 'error');
  }
}

function renderLocalHistory() {
  const stats = state.historyStats || {};
  const cards = [
    ['总记录', stats.total ?? 0, '次'], ['合格', stats.qualified ?? 0, '次'],
    ['未合格', stats.unqualified ?? 0, '次'], ['合格率', stats.passRate ?? 0, '%'],
    ['合格里程', stats.qualifiedKm ?? 0, 'km'],
  ];
  $('historyStats').innerHTML = cards.map(([label, value, unit]) =>
    `<div><small>${label}</small><strong>${esc(value)}<em>${unit}</em></strong></div>`).join('');
  const rows = state.historyRecords;
  setOutput('historyCount', `${rows.length} 条记录`);
  $('historyEmpty').hidden = rows.length > 0;
  $('historyBody').innerHTML = rows.map((record) => {
    const result = recordResult(record);
    const settings = record.settings || {};
    const when = record.finishedAt || record.startedAt || '';
    let timeText = `${record.date || ''} ${when.slice(11, 16)}`;
    const date = new Date(when);
    if (!Number.isNaN(date.getTime())) timeText = date.toLocaleString('zh-CN', { month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit', hour12: false });
    const genderLabel = record.gender === 'female' ? '女' : (record.gender === 'male' ? '男' : '--');
    return `<tr>
      <td><input type="checkbox" class="history-check" data-id="${esc(record.id)}" aria-label="选择记录用于对比" ${state.selectedHistory.has(record.id) ? 'checked' : ''}></td>
      <td>${esc(timeText)}</td>
      <td><strong class="cell-primary">${esc(record.account || '--')}</strong><small class="cell-note">${esc(record.taskName || '')}</small></td>
      <td>${esc(record.distanceKm)} km / ${esc(formatDuration(record.durationS || 0))}<small class="cell-note">${genderLabel} · 配速 ${esc(record.pace)} · 任务点 ${esc(record.marks)} 个</small></td>
      <td><span class="result-pill ${result.tone}">${result.text}</span></td>
      <td class="message-cell">${esc(record.message || '')}</td>
      <td><div class="table-actions"><button class="mini-btn" data-history-apply="${esc(record.id)}">复用参数</button></div></td>
    </tr>`;
  }).join('');
  $('historyBody').querySelectorAll('.history-check').forEach((box) => {
    box.addEventListener('change', () => {
      if (box.checked) {
        if (state.selectedHistory.size >= 2) state.selectedHistory.delete([...state.selectedHistory][0]);
        state.selectedHistory.add(box.dataset.id);
      } else state.selectedHistory.delete(box.dataset.id);
      renderLocalHistory();
    });
  });
  $('historyBody').querySelectorAll('[data-history-apply]').forEach((button) => {
    button.addEventListener('click', () => { void applyHistoryRecord(button.dataset.historyApply); });
  });
  $('compareHistory').disabled = state.selectedHistory.size !== 2;
  $('compareHistory').textContent = state.selectedHistory.size === 2 ? '对比所选' : '对比所选（选 2 条）';
  $('compareResult').hidden = true;
}

function compareSelectedHistory() {
  const [firstId, secondId] = [...state.selectedHistory];
  const a = state.historyRecords.find((item) => item.id === firstId);
  const b = state.historyRecords.find((item) => item.id === secondId);
  if (!a || !b) return;
  const labels = [['距离 km', 'distanceKm'], ['总时长 秒', 'durationS'], ['配速 min/km', 'pace'], ['打卡点', 'marks']];
  const cell = (label, key) => `<div><small>${label}</small><strong>${esc(a[key])} → ${esc(b[key])}　Δ ${round(Number(b[key]) - Number(a[key]), 2)}</strong></div>`;
  const box = $('compareResult');
  box.innerHTML = `<h2>记录对比 <small>A（较新）→ B</small></h2><div class="compare-grid">
    ${labels.map(([label, key]) => cell(label, key)).join('')}
    <div><small>标准</small><strong>${a.gender === 'female' ? '女生' : '男生'} → ${b.gender === 'female' ? '女生' : '男生'}</strong></div>
    <div><small>结果</small><strong>${recordResult(a).text} → ${recordResult(b).text}</strong></div>
    <div><small>A 文案</small><strong>${esc(a.message || '--')}</strong></div>
    <div><small>B 文案</small><strong>${esc(b.message || '--')}</strong></div>
  </div>`;
  box.hidden = false;
}

async function applyHistoryRecord(id) {
  try {
    const data = await apiRequest('/api/history/apply', { method: 'POST', body: { id } });
    state.config = data.config;
    state.draft = clone(data.config.run);
    state.plan = null;
    state.renderedPlanId = null;
    state.planStatus = 'updating';
    state.planError = '';
    setSync('saving', '正在复用历史参数');
    applyControls();
    renderAll();
    closeSettings();
    toast('已复用该轮参数并切回跑步页', 'success');
    schedulePlan(0, false);
  } catch (error) {
    toast(`复用参数失败：${error.message}`, 'error');
  }
}

function remoteResultBadge(record) {
  if (record.qualified === true) return { text: '合格', tone: 'good' };
  if (record.qualified === false) return { text: '不合格', tone: 'bad' };
  return { text: '结果未知', tone: 'warn' };
}

function shortDateTime(value) {
  const text = String(value || '').trim();
  if (!text) return '--';
  return text.replace('T', ' ').replace(/\//g, '-').slice(0, 16);
}

function renderHistoryTabs() {
  document.querySelectorAll('[data-history-tab]').forEach((button) => {
    const active = button.dataset.historyTab === state.historyTab;
    button.classList.toggle('active', active);
    button.setAttribute('aria-selected', active ? 'true' : 'false');
  });
  $('historyRemotePanel').hidden = state.historyTab !== 'remote';
  $('historyLocalPanel').hidden = state.historyTab !== 'local';
}

async function refreshRemoteHistory({ silent = false } = {}) {
  const request = ++state.remoteHistoryRequest;
  state.remoteHistory.loading = true;
  state.remoteHistory.error = '';
  if (!silent) renderRemoteHistory();
  try {
    const data = await apiRequest('/api/remote-history');
    if (request !== state.remoteHistoryRequest) return;
    state.remoteHistory.records = data.records || [];
    state.remoteHistory.loaded = true;
    state.remoteHistory.loading = false;
    state.remoteHistory.error = '';
    state.remoteHistory.snapshot = data.snapshot === true;
    state.remoteHistory.snapshotAt = data.snapshotAt || '';
    state.remoteHistory.warning = data.warning || '';
    if (state.selectedRemoteId && !state.remoteHistory.records.some((item) => item.id === state.selectedRemoteId)) {
      state.selectedRemoteId = null;
      state.replayDetail = null;
      state.replayDetailLoading = false;
      state.replayDetailError = '';
    }
    renderRemoteHistory();
    renderReplayDetail();
    renderReplayState();
  } catch (error) {
    if (request !== state.remoteHistoryRequest) return;
    state.remoteHistory.loading = false;
    state.remoteHistory.error = error.message || '读取学校历史失败';
    renderRemoteHistory();
    renderReplayState();
    if (!silent) toast(`读取学校历史失败：${state.remoteHistory.error}`, 'error', 4200);
  }
}

function renderRemoteHistory() {
  if (!state.config) return;
  const view = state.remoteHistory;
  const records = view.records || [];
  const config = state.config;
  $('remoteHistoryCount').textContent = view.loading && !records.length
    ? '学校历史 · 正在读取' : `学校历史 · ${records.length} 条`;
  $('remoteHistorySource').textContent = `账号 ${config.username || '--'} · ${config.schoolName || '学校未设置'} · 只读取学校已保存的历史记录`;
  const badge = $('remoteHistoryBadge');
  badge.textContent = view.error ? '读取失败'
    : (view.loading ? '读取中'
      : (view.snapshot ? '离线快照' : (view.loaded ? `${records.length} 条` : '未读取')));
  badge.classList.toggle('neutral', !view.loaded || view.loading || !!view.error
    || view.snapshot || records.length === 0);
  const refresh = $('refreshRemoteHistory');
  refresh.disabled = !!view.loading;
  refresh.textContent = view.loading ? '正在读取…' : (view.loaded ? '重新读取学校历史' : '读取学校历史');
  const stateBox = $('remoteHistoryState');
  let message = '';
  if (view.loading && !records.length) message = '正在从学校服务端读取历史记录…';
  else if (view.error && !records.length) message = `读取失败：${view.error}`;
  else if (view.snapshot && records.length) {
    message = `学校接口暂时不可用，显示 ${view.snapshotAt || '上次成功读取'} 保存的本机快照（${records.length} 条）`
      + (view.warning ? `：${view.warning}` : '');
  }
  else if (view.loaded && !records.length) message = '学校服务端暂无可复现的历史跑步记录。';
  else if (view.error) message = `刷新失败，仍显示上次读取的 ${records.length} 条：${view.error}`;
  stateBox.textContent = message;
  stateBox.hidden = !message;
  stateBox.classList.toggle('error', !!view.error);
  $('remoteHistoryTableWrap').hidden = records.length === 0;
  $('remoteHistoryBody').innerHTML = records.map((record) => {
    const result = remoteResultBadge(record);
    const distance = record.distanceKm != null ? `${Number(record.distanceKm).toFixed(2)} km` : '--';
    const duration = record.durationS != null ? formatDuration(record.durationS) : '--';
    const pace = record.pace != null ? `配速 ${Number(record.pace).toFixed(2)}` : '配速 --';
    const selected = record.id === state.selectedRemoteId;
    return `<tr class="${selected ? 'selected-row' : ''}" data-remote-row="${esc(record.id)}">
      <td><strong>${esc(shortDateTime(record.endTime || record.startTime))}</strong><br><small class="subtle">开始 ${esc(shortDateTime(record.startTime))}</small></td>
      <td>${esc(record.taskName || '--')}<br><small class="subtle">记录 ${esc(record.id)}</small></td>
      <td>${esc(distance)} / ${esc(duration)}<br><small class="subtle">${esc(pace)} min/km</small></td>
      <td><span class="result-pill ${result.tone}">${result.text}</span></td>
      <td><button class="mini-btn" type="button" data-remote-view="${esc(record.id)}">${selected ? '已选择' : '查看轨迹'}</button></td>
    </tr>`;
  }).join('');
  $('remoteHistoryBody').querySelectorAll('[data-remote-view]').forEach((button) => {
    button.addEventListener('click', () => { void selectRemoteRecord(button.dataset.remoteView); });
  });
}

async function selectRemoteRecord(id) {
  if (state.job && state.job.status === 'running') {
    toast('有任务正在执行，请等待结束后再读取历史轨迹', 'info');
    return;
  }
  if (state.selectedRemoteId === id && (state.replayDetail || state.replayDetailLoading)) return;
  state.selectedRemoteId = id;
  state.replayDetail = null;
  state.replayDetailError = '';
  state.replayDetailLoading = true;
  renderRemoteHistory();
  renderReplayDetail();
  renderReplayState();
  try {
    const data = await apiRequest('/api/remote-history/detail', { method: 'POST', body: { id } });
    if (state.selectedRemoteId !== id) return;
    state.replayDetail = data;
    state.replayDetailLoading = false;
    if (data.snapshot) {
      toast(`学校接口暂时不可用，已加载 ${data.snapshotAt || '上次保存'} 的本机轨迹快照`, 'info', 4200);
    }
    renderReplayDetail();
    renderReplayState();
  } catch (error) {
    if (state.selectedRemoteId !== id) return;
    state.replayDetailLoading = false;
    state.replayDetailError = error.message || '读取原始轨迹失败';
    renderReplayDetail();
    renderReplayState();
    toast(`读取原始轨迹失败：${state.replayDetailError}`, 'error', 4200);
  }
}

function renderReplayMap(points) {
  const svg = $('replayMapSvg');
  const windowEl = $('replayMapWindow');
  svg.replaceChildren();
  const projection = projectRoute(points || [], [], 800, 520, 72);
  if (!projection.path) {
    windowEl.dataset.state = 'empty';
    return;
  }
  windowEl.dataset.state = 'ready';
  const defs = svgElement('defs');
  const gradient = svgElement('linearGradient', { id: 'replayGradient', x1: '0%', y1: '0%', x2: '100%', y2: '100%' });
  gradient.appendChild(svgElement('stop', { offset: '0%', 'stop-color': '#1f5fcc' }));
  gradient.appendChild(svgElement('stop', { offset: '100%', 'stop-color': '#167a57' }));
  defs.appendChild(gradient);
  svg.appendChild(defs);
  svg.appendChild(svgElement('path', { d: projection.path, class: 'route-shadow' }));
  svg.appendChild(svgElement('path', {
    d: projection.path, class: 'route-path replay-route-path', pathLength: '1',
    style: 'stroke: url(#replayGradient)',
  }));
  projection.points.forEach((point, index) => {
    if (index !== 0 && index !== projection.points.length - 1) {
      svg.appendChild(svgElement('circle', { cx: point.x, cy: point.y, r: 3.2, class: 'replay-point-dot' }));
    }
  });
  const first = projection.points[0];
  const last = projection.points[projection.points.length - 1];
  svg.appendChild(svgElement('circle', { cx: first.x, cy: first.y, r: 11, class: 'start-ring' }));
  svg.appendChild(svgElement('circle', { cx: first.x, cy: first.y, r: 6, class: 'start-dot' }));
  svg.appendChild(svgElement('circle', { cx: last.x, cy: last.y, r: 10, class: 'end-ring' }));
  svg.appendChild(svgElement('circle', { cx: last.x, cy: last.y, r: 4.5, class: 'end-dot' }));
}

function renderReplayDetail() {
  const empty = $('replayEmpty');
  const detailBox = $('replayDetail');
  const badge = $('replayPointBadge');
  const detail = state.replayDetail;
  empty.classList.remove('error');
  if (state.replayDetailLoading) {
    empty.hidden = false;
    empty.textContent = '正在读取原始轨迹点…';
    detailBox.hidden = true;
    badge.textContent = '读取中';
    badge.classList.add('neutral');
    return;
  }
  if (state.replayDetailError) {
    empty.hidden = false;
    empty.textContent = state.replayDetailError;
    empty.classList.add('error');
    detailBox.hidden = true;
    badge.textContent = '读取失败';
    badge.classList.add('neutral');
    return;
  }
  if (!detail) {
    empty.hidden = false;
    empty.textContent = state.remoteHistory.records.length
      ? '先在左侧选择一条学校历史记录，再查看原始轨迹并复现。'
      : '读取学校历史后，在左侧选择一条记录。';
    detailBox.hidden = true;
    badge.textContent = '未选择';
    badge.classList.add('neutral');
    return;
  }
  empty.hidden = true;
  detailBox.hidden = false;
  badge.textContent = `${detail.pointCount || 0} 个原始点`;
  badge.classList.toggle('neutral', !detail.replayable);
  const result = remoteResultBadge(detail);
  const chips = [
    `<span class="replay-meta-chip"><small>原记录结果</small><span class="result-pill ${result.tone}">${result.text}</span></span>`,
    `<span class="replay-meta-chip"><small>里程</small><strong>${detail.distanceKm != null ? Number(detail.distanceKm).toFixed(2) : '--'} km</strong></span>`,
    `<span class="replay-meta-chip"><small>时长</small><strong>${detail.durationS != null ? formatDuration(detail.durationS) : '--'}</strong></span>`,
    `<span class="replay-meta-chip"><small>配速</small><strong>${detail.pace != null ? Number(detail.pace).toFixed(2) : '--'} min/km</strong></span>`,
    `<span class="replay-meta-chip"><small>步频</small><strong>${detail.cadence != null ? esc(detail.cadence) : '--'} spm</strong></span>`,
    `<span class="replay-meta-chip"><small>开始</small><strong>${esc(shortDateTime(detail.startTime))}</strong></span>`,
    `<span class="replay-meta-chip"><small>结束</small><strong>${esc(shortDateTime(detail.endTime))}</strong></span>`,
  ];
  if (detail.snapshot) {
    chips.unshift(`<span class="replay-meta-chip"><small>离线快照</small><strong>${esc(detail.snapshotAt || '已保存')}</strong></span>`);
  }
  $('replayMeta').innerHTML = chips.join('');
  renderReplayMap(detail.points || []);
  $('replayPointsCount').textContent = String((detail.points || []).length);
  $('replayPointsBody').innerHTML = (detail.points || []).map((point, index) => `<tr>
    <td>${index + 1}</td>
    <td class="mono-cell">${Number(point.lon).toFixed(6)}, ${Number(point.lat).toFixed(6)}</td>
    <td>${esc(point.runMileage)}</td>
    <td>${esc(point.runTime)}</td>
    <td>${esc(point.speed ?? '--')}</td>
  </tr>`).join('');
}

function renderReplayState() {
  const button = $('startReplayButton');
  const box = $('replayStatus');
  if (!button || !box) return;
  const job = state.job;
  const running = !!(job && job.status === 'running');
  const detail = state.replayDetail;
  const ready = !!(detail && detail.id === state.selectedRemoteId && detail.replayable);
  button.disabled = !ready || running || state.replayStarting || state.replayDetailLoading;
  button.textContent = state.replayStarting ? '正在启动复现…'
    : (running && job.kind === 'replay' ? '正在复现…' : (running ? '其他任务执行中' : '复现并上传这条记录'));
  if (job && job.kind === 'replay') {
    box.hidden = false;
    let tone = 'running';
    let text = '';
    if (job.status === 'running') {
      text = `正在复现${job.sourceTitle ? `《${job.sourceTitle}》` : '所选历史成绩'}：${job.message || '处理中'}（${job.progressPoints || 0}/${job.totalPoints || 0} 点）`;
    } else if (job.status === 'succeeded') {
      tone = 'success';
      text = `复现完成：${job.sourceTitle ? `《${job.sourceTitle}》` : '所选历史成绩'} · ${job.message || '已完成'}`;
    } else if (job.status === 'unqualified') {
      tone = 'error';
      text = `原始轨迹已上传，但本次结果未合格：${job.message || '学校判定未合格'}`;
    } else {
      tone = 'error';
      text = `复现未完成${job.recordId ? '（已创建新的学校记录）' : ''}：${job.message || '请查看底部日志'}`;
    }
    box.dataset.tone = tone;
    box.textContent = text;
    return;
  }
  if (running) {
    box.hidden = false;
    box.dataset.tone = 'running';
    box.textContent = '已有其他任务正在执行，结束后才能复现历史记录。';
    return;
  }
  if (ready === false && detail && detail.id === state.selectedRemoteId && !detail.replayable) {
    box.hidden = false;
    box.dataset.tone = 'warning';
    box.textContent = detail.notReplayableReason || '该记录没有可用于复现的原始轨迹点。';
    return;
  }
  box.hidden = true;
  box.textContent = '';
}

async function startReplay() {
  const detail = state.replayDetail;
  if (!detail || detail.id !== state.selectedRemoteId || !detail.replayable) {
    toast('请先选择一条包含原始轨迹的历史记录', 'info');
    return;
  }
  if (state.job && state.job.status === 'running') {
    toast('已有任务正在执行，请等待结束', 'info');
    return;
  }
  if (state.replayStarting) return;
  const when = detail.endTime || detail.startTime || '该次';
  if (!window.confirm(`将按 ${when} 的「${detail.taskName || '历史跑步'}」（${detail.pointCount} 个原始点）复现并新建一条跑步记录，是否继续？`)) return;
  state.replayStarting = true;
  renderReplayState();
  try {
    const data = await apiRequest('/api/replay', { method: 'POST', body: { id: detail.id } });
    state.job = data.job;
    renderAll();
    renderReplayState();
    toast('复现已开始，底部日志会显示原始轨迹上传进度', 'info', 4200);
    void poll();
  } catch (error) {
    toast(`启动复现失败：${error.message}`, 'error', 4600);
  } finally {
    state.replayStarting = false;
    if (state.activePage === 'history') renderReplayState();
  }
}

function setHistoryTab(tab) {
  state.historyTab = tab === 'local' ? 'local' : 'remote';
  renderHistoryTabs();
  renderReplayDetail();
  renderReplayState();
  if (state.historyTab === 'local') void refreshHistory();
  else if (!state.remoteHistory.loaded && !state.remoteHistory.loading) void refreshRemoteHistory();
}

function openHistoryPage() {
  state.historyTab = 'remote';
  renderHistoryTabs();
  renderRemoteHistory();
  renderReplayDetail();
  renderReplayState();
  activatePage('history');
  void refreshHistory();
  void refreshRemoteHistory();
}

/* ── schedule page ─────────────────────────────────────────────── */
function selectedScheduleMode() {
  const active = document.querySelector('#scheduleMode button.active');
  return active && active.dataset.scheduleMode === 'history' ? 'history' : 'planned';
}

function setScheduleMode(mode) {
  const wanted = mode === 'history' ? 'history' : 'planned';
  document.querySelectorAll('#scheduleMode button').forEach((button) => {
    const active = button.dataset.scheduleMode === wanted;
    button.classList.toggle('active', active);
    button.setAttribute('aria-checked', active ? 'true' : 'false');
  });
  renderScheduleModeFields();
}

function renderScheduleModeFields() {
  const mode = selectedScheduleMode();
  $('schedulePlannedFields').hidden = mode !== 'planned';
  $('scheduleHistoryFields').hidden = mode !== 'history';
  renderSchedulePlannedSummary();
  renderScheduleHistoryInfo();
}

function renderSchedulePlannedSummary() {
  const run = state.config && state.config.run;
  if (!run) {
    setOutput('schedulePlannedSummary', '正在读取当前路线参数…');
    return;
  }
  const route = ROUTE_LABELS[run.route] || run.route || '环线';
  const pace = Number(run.pace || (run.duration_s / 60 / run.dist_km)).toFixed(2);
  setOutput('schedulePlannedSummary',
    `${route} · ${Number(run.dist_km).toFixed(1)} 公里 · ${formatDuration(run.duration_s)} · 平均配速 ${pace} · ${run.n_points} 个轨迹点`);
}

function syncScheduleWindowField() {
  const useWindow = $('scheduleUseWindow').checked;
  $('scheduleWindowField').hidden = !useWindow;
  if (!useWindow) $('scheduleWindowEnd').value = '';
}

const SCHEDULE_HISTORY_LIMIT = 20;

function scheduleHistorySavedItems() {
  const saved = (state.config && state.config.schedule) || {};
  if (Array.isArray(saved.historyItems) && saved.historyItems.length) {
    return saved.historyItems
      .filter((item) => item && typeof item.id === 'string' && item.id)
      .map((item) => ({ id: item.id, title: String(item.title || '') }));
  }
  return saved.historyId ? [{ id: saved.historyId, title: String(saved.historyTitle || '') }] : [];
}

function populateScheduleHistoryOptions() {
  const list = $('scheduleHistoryList');
  if (!list) return;
  const records = state.remoteHistory.records || [];
  const known = new Set(records.map((record) => record.id));
  const selected = state.scheduleHistorySelected;
  const savedItems = scheduleHistorySavedItems();
  const items = [];
  for (const item of savedItems) {
    if (!known.has(item.id) && selected.has(item.id)) {
      items.push(`<label class="schedule-history-option unavailable selected"><input type="checkbox" data-schedule-history="${esc(item.id)}" checked><span><strong>${esc(item.title || '已保存的历史成绩')}</strong><small>当前学校列表未显示这条记录；保存时会重新核对完整轨迹是否仍可复现。</small></span></label>`);
    }
  }
  for (const record of records) {
    const when = shortDateTime(record.endTime || record.startTime);
    const distance = record.distanceKm != null ? `${Number(record.distanceKm).toFixed(2)} km` : '距离未知';
    const duration = record.durationS != null ? formatDuration(record.durationS) : '时长未知';
    const result = remoteResultBadge(record);
    const isSelected = selected.has(record.id);
    items.push(`<label class="schedule-history-option${isSelected ? ' selected' : ''}"><input type="checkbox" data-schedule-history="${esc(record.id)}"${isSelected ? ' checked' : ''}><span><strong>${esc(`${when} · ${record.taskName || '跑步记录'}`)}</strong><small>${esc(`${distance} · ${duration} · 学校记录：${result.text}`)}</small></span></label>`);
  }
  if (items.length) {
    list.innerHTML = items.join('');
    list.querySelectorAll('[data-schedule-history]').forEach((checkbox) => {
      checkbox.addEventListener('change', () => {
        if (checkbox.checked && state.scheduleHistorySelected.size >= SCHEDULE_HISTORY_LIMIT) {
          checkbox.checked = false;
          toast(`定时复现最多同时选择 ${SCHEDULE_HISTORY_LIMIT} 条历史成绩`, 'info', 3600);
          return;
        }
        if (checkbox.checked) state.scheduleHistorySelected.add(checkbox.dataset.scheduleHistory);
        else state.scheduleHistorySelected.delete(checkbox.dataset.scheduleHistory);
        checkbox.closest('.schedule-history-option')?.classList.toggle('selected', checkbox.checked);
        renderScheduleHistoryInfo();
      });
    });
  } else {
    const text = state.scheduleHistoryLoading || state.remoteHistory.loading
      ? '正在读取学校历史记录…' : '当前没有可选择的历史成绩；可点击“刷新可复现记录”重试。';
    list.innerHTML = `<p class="field-hint">${esc(text)}</p>`;
  }
  renderScheduleHistoryInfo();
}

function renderScheduleHistoryInfo() {
  const box = $('scheduleHistoryInfo');
  if (!box) return;
  const records = state.remoteHistory.records || [];
  const selectedIds = [...state.scheduleHistorySelected];
  const selectedRecords = selectedIds.map((id) => records.find((item) => item.id === id)).filter(Boolean);
  const savedTitles = new Map(scheduleHistorySavedItems().map((item) => [item.id, item.title]));
  const missing = selectedIds.filter((id) => !records.some((item) => item.id === id));
  const view = state.remoteHistory;
  const parts = [];
  if (state.scheduleHistoryLoading || (view.loading && !records.length)) {
    parts.push('正在读取学校历史记录…');
  }
  if (selectedIds.length) {
    const names = selectedRecords.map((record) => record.taskName || '跑步记录');
    const shown = names.slice(0, 4);
    if (missing.length) shown.push(...missing.slice(0, 4 - shown.length).map((id) => savedTitles.get(id) || '已保存的历史成绩'));
    const more = selectedIds.length - shown.length;
    parts.push(`已选 ${selectedIds.length} 条${shown.length ? `：${shown.join('、')}${more > 0 ? ` 等 ${selectedIds.length} 条` : ''}` : ''}。`);
    if (selectedIds.length > 1) parts.push('每次触发会在所选记录中随机抽取一条，并自动避开上一次用过的记录。');
    else parts.push('只选了一条时每次都会复现这一条；建议多选几条以减少重复。');
    if (missing.length) parts.push(`其中 ${missing.length} 条当前列表未显示，保存时会重新核对是否仍可复现。`);
    parts.push('保存时会逐条确认完整原始轨迹；最终结果以学校对本次提交的结论为准。');
  } else if (!view.loading) {
    parts.push('请至少选择一份以前的历史成绩；可多选，最多 20 条。');
  }
  if (view.snapshot && records.length) {
    parts.push(`学校接口暂时不可用，当前显示 ${view.snapshotAt || '上次保存'} 的本机快照；只有已缓存完整轨迹的记录才能离线复现。`);
  } else if (view.error) {
    parts.push(`读取学校历史失败：${view.error}${records.length ? '；仍可使用上次列表。' : ''}`);
  } else if (view.loaded && records.length) {
    parts.push(`当前账号共有 ${records.length} 条可读取的历史记录。`);
  }
  box.textContent = parts.join(' ');
  box.classList.toggle('error', !!view.error && !records.length);
  setOutput('scheduleHistorySelectedCount', `已选 ${selectedIds.length} / ${SCHEDULE_HISTORY_LIMIT} 条`);
  if ($('refreshScheduleHistory')) {
    $('refreshScheduleHistory').disabled = state.scheduleHistoryLoading;
    $('refreshScheduleHistory').textContent = state.scheduleHistoryLoading ? '正在读取…' : '刷新可复现记录';
  }
}

async function refreshScheduleHistory({ silent = false } = {}) {
  if (state.scheduleHistoryLoading) return;
  state.scheduleHistoryLoading = true;
  renderScheduleHistoryInfo();
  await refreshRemoteHistory({ silent: true });
  state.scheduleHistoryLoading = false;
  populateScheduleHistoryOptions();
  if (!silent) {
    if (state.remoteHistory.error) toast(`刷新历史成绩失败：${state.remoteHistory.error}`, 'error', 4600);
    else if (state.remoteHistory.snapshot) toast('学校接口暂时不可用，已读取本机历史快照', 'info', 4200);
    else toast(`已读取 ${state.remoteHistory.records.length} 条历史成绩`, 'success');
  }
}

function populateScheduleForm() {
  const schedule = (state.config && state.config.schedule) || {};
  $('scheduleEnabled').checked = !!schedule.enabled;
  $('scheduleTime').value = schedule.time || '07:30';
  $('scheduleUseWindow').checked = !!schedule.windowEnd;
  $('scheduleWindowEnd').value = schedule.windowEnd || '';
  syncScheduleWindowField();
  $('scheduleSkipQualified').checked = schedule.skipIfQualified !== false;
  const days = new Set(String(schedule.days || '1,2,3,4,5,6,7').split(','));
  document.querySelectorAll('#scheduleDays button').forEach((button) => {
    button.classList.toggle('active', days.has(button.dataset.day));
  });
  state.scheduleHistorySelected = new Set(scheduleHistorySavedItems().map((item) => item.id));
  setScheduleMode(schedule.mode || 'planned');
  populateScheduleHistoryOptions();
  renderScheduleStatus();
}

function renderScheduleStatus() {
  const status = state.schedulerStatus || {};
  const schedule = (state.config && state.config.schedule) || {};
  const enabled = status.enabled ?? schedule.enabled ?? false;
  const time = status.time || schedule.time || '07:30';
  const windowEnd = status.windowEnd ?? schedule.windowEnd ?? '';
  const days = String(status.days || schedule.days || '1,2,3,4,5,6,7');
  const skip = status.skipIfQualified ?? schedule.skipIfQualified ?? true;
  const mode = status.mode || schedule.mode || 'planned';
  const historyTitle = status.historyTitle || schedule.historyTitle || '';
  const historyCount = Number.isInteger(status.historyCount) ? status.historyCount
    : (Array.isArray(schedule.historyItems) ? schedule.historyItems.length : (schedule.historyId ? 1 : 0));
  const ownerMismatch = mode === 'history'
    && (status.historyBelongsToCurrentAccount ?? schedule.historyBelongsToCurrentAccount) === false;
  const error = status.error || '';
  const dayNames = { '1': '一', '2': '二', '3': '三', '4': '四', '5': '五', '6': '六', '7': '日' };
  const lastMap = {
    triggered: '已按计划触发', triggered_manual: '已立即触发一次',
    skipped_qualified: '当天已合格，跳过', busy: '已有任务，跳过', failed: '触发失败',
    missed: '错过后已跳过，不补跑', rescheduled: '已重新排期', disabled: '未启用',
  };
  const timeLabel = windowEnd ? `${time}–${windowEnd}（随机选择一个时刻）` : time;
  const modeLabel = mode === 'history'
    ? (historyCount > 1
      ? `复现历史成绩（已选 ${historyCount} 条，每次随机并避开上一次）`
      : `复现历史成绩${historyTitle ? `《${historyTitle}》` : ''}`)
    : '自规划路线';
  const weekLabel = `周${days.split(',').map((d) => dayNames[d] || d).join('、周')}`;
  setOutput('scheduleEnabledBadge', enabled ? '已启用' : '未启用');
  $('scheduleEnabledBadge').classList.toggle('neutral', !enabled);
  $('scheduleStatus').innerHTML = `<div class="sheet-section-head"><h2>运行状态</h2><span class="live-label"><span></span>程序内调度</span></div>
    <div class="status-row"><span>当前状态</span><strong>${enabled ? '已启用' : '未启用'}</strong></div>
    <div class="status-row"><span>执行内容</span><strong>${esc(modeLabel)}</strong></div>
    <div class="status-row"><span>执行时间</span><strong>${esc(timeLabel)}</strong></div>
    <div class="status-row"><span>生效星期</span><strong>${esc(weekLabel)}</strong></div>
    <div class="status-row"><span>当天已合格则跳过</span><strong>${skip ? '开启' : '关闭'}</strong></div>
    <div class="status-row"><span>下次预计执行</span><strong>${status.nextRun ? esc(status.nextRun) : '--'}</strong></div>
    <div class="status-row"><span>最近触发结果</span><strong>${esc(lastMap[status.lastResult] || status.lastResult || '待命')}</strong></div>
    ${status.lastAttempt ? `<div class="status-row"><span>最近触发时间</span><strong>${esc(status.lastAttempt)}</strong></div>` : ''}
    ${status.lastMessage ? `<div class="status-row"><span>最近说明</span><strong>${esc(status.lastMessage)}</strong></div>` : ''}
    <div class="status-row"><span>今日本机合格次数</span><strong>${esc(status.todayQualified ?? state.historyStats?.todayQualified ?? 0)}</strong></div>
    ${error ? `<div class="schedule-status-error" role="alert">${esc(error)}</div>` : ''}
    ${ownerMismatch ? '<div class="schedule-status-error" role="alert">这份定时的历史成绩属于其他账号或学校，自动触发会停止。请在历史记录区域重新选择当前账号的成绩并保存。</div>' : ''}
    <p class="field-hint">定时只在程序运行期间生效；已有任务执行中会跳过本次并写入日志。错过计划超过容错时间不会补跑。首次启用前建议先在目标跑区和账号下预览路线或核对历史轨迹，最终结果以服务端返回为准。</p>`;
  const saving = !!state.scheduleSaving;
  const runningNow = !!state.scheduleRunningNow;
  const ordinaryBusy = !!((state.job && state.job.status === 'running')
    || (state.batch && state.batch.running));
  $('saveSchedule').disabled = saving;
  $('saveSchedule').textContent = saving ? '正在保存…' : '保存定时设置';
  $('runScheduleNow').disabled = runningNow || ordinaryBusy || !!error || ownerMismatch;
  $('runScheduleNow').textContent = runningNow ? '正在触发…' : '立即按已保存计划执行一次';
}

async function saveSchedule() {
  if (state.scheduleSaving) return;
  const days = [...document.querySelectorAll('#scheduleDays button.active')].map((b) => b.dataset.day).join(',');
  if (!days) { toast('至少选择一天', 'error'); return; }
  if (!$('scheduleTime').value) { toast('请选择执行时间', 'error'); return; }
  const mode = selectedScheduleMode();
  const useWindow = $('scheduleUseWindow').checked;
  const windowEnd = useWindow ? $('scheduleWindowEnd').value : '';
  if (useWindow && !windowEnd) { toast('请选择时间范围的结束时间', 'error'); return; }
  if (useWindow && windowEnd === $('scheduleTime').value) {
    toast('开始时间与结束时间不能相同；固定时刻请关闭随机时间范围', 'error'); return;
  }
  const historyIds = mode === 'history' ? [...state.scheduleHistorySelected] : [];
  if (mode === 'history' && !historyIds.length) { toast('请至少选择一条要复现的历史成绩', 'error'); return; }
  if (mode === 'history' && historyIds.length > SCHEDULE_HISTORY_LIMIT) {
    toast(`定时复现最多同时选择 ${SCHEDULE_HISTORY_LIMIT} 条历史成绩`, 'error'); return;
  }
  state.scheduleSaving = true;
  renderScheduleStatus();
  try {
    const data = await apiRequest('/api/schedule', { method: 'POST', body: {
      enabled: $('scheduleEnabled').checked, time: $('scheduleTime').value, days,
      windowEnd, mode, historyItems: historyIds.map((id) => ({ id })),
      skipIfQualified: $('scheduleSkipQualified').checked,
    } });
    state.config = data.config;
    state.schedulerStatus = data.scheduler;
    populateScheduleForm();
    const saved = data.config.schedule;
    const how = saved.mode === 'history'
      ? ((saved.historyItems || []).length > 1
        ? `从 ${saved.historyItems.length} 条历史成绩中随机复现（避开上一次）`
        : `复现《${saved.historyTitle || '历史成绩'}》`) : '自规划路线';
    const range = saved.windowEnd ? `在 ${saved.time}–${saved.windowEnd} 内随机选择一个时刻` : `每天 ${saved.time}`;
    toast(saved.enabled ? `定时刷已启用：${range}，${how}` : `定时设置已保存但未启用：${how}`, 'success', 4600);
  } catch (error) {
    toast(`保存定时设置失败：${error.message}`, 'error');
  } finally {
    state.scheduleSaving = false;
    renderScheduleStatus();
  }
}

async function runScheduleNow() {
  if (state.scheduleRunningNow) return;
  if (!confirm('将立即按上次保存的定时计划向学校创建一次真实跑步记录；未保存的修改不会生效。确认立即执行？')) return;
  state.scheduleRunningNow = true;
  renderScheduleStatus();
  try {
    const data = await apiRequest('/api/schedule/run-now', { method: 'POST', body: {} });
    state.schedulerStatus = data.scheduler;
    if (data.job) state.job = data.job;
    renderScheduleStatus();
    toast('已按上次保存的定时计划触发一次，请在执行状态和日志中查看结果', 'success', 4600);
  } catch (error) {
    toast(`立即执行未启动：${error.message}`, 'error', 5200);
  } finally {
    state.scheduleRunningNow = false;
    renderScheduleStatus();
  }
}

async function openSchedulePage() {
  activatePage('schedule');
  populateScheduleForm();
  await refreshScheduleHistory({ silent: true });
}

/* ── batch accounts page ───────────────────────────────────────── */
function batchEligibleAccounts() {
  return (state.accounts || []).filter((account) => !account.isMainAccount);
}

async function refreshAccounts() {
  try {
    const data = await apiRequest('/api/accounts');
    state.accounts = data.accounts || [];
    state.batch = data.batch || state.batch;
    renderAccounts();
    renderBatchStatus();
  } catch (error) {
    toast(`加载批量账号失败：${error.message}`, 'error');
  }
}

function populateAccountSchools() {
  const select = $('accountSchool');
  const current = select.value || (state.config && state.config.schoolId) || '';
  select.innerHTML = state.schools.map((school) =>
    `<option value="${esc(school.id)}">${esc(school.name)}（ID ${esc(school.id)}）${school.privateNetwork ? ' · 内网' : ''}</option>`).join('');
  if (current) select.value = current;
}

function renderAccounts() {
  const list = state.accounts || [];
  const running = !!(state.batch && state.batch.running);
  const interacting = state.batchActionBusy || !!state.accountFaceEnrolling;
  const mainRunning = !!(state.job && state.job.status === 'running');
  const usablePhotos = (state.faceItems || []).filter(facePhotoUsable);
  setOutput('accountCountText', `${list.length} 个`);
  $('accountsEmpty').hidden = list.length > 0;
  $('accountsBody').innerHTML = list.map((account) => {
    const username = esc(account.username);
    const assigned = (state.faceItems || []).find((photo) => photo.id === account.facePhotoId);
    const unavailable = !!account.facePhotoId && (!assigned || !assigned.usable);
    let photoOptions = '<option value="">未指定（刷脸任务不会执行）</option>';
    if (unavailable) {
      const reason = assigned ? '指定照片需先压缩' : '原指定照片已不在本机';
      photoOptions += `<option value="${esc(account.facePhotoId)}" selected disabled>${reason}</option>`;
    }
    photoOptions += usablePhotos.map((photo) => `<option value="${esc(photo.id)}"${photo.id === account.facePhotoId ? ' selected' : ''}>照片 #${esc(String(photo.id).slice(0, 8))} · ${formatFaceBytes(photo.size)}</option>`).join('');
    const editable = !running && !interacting && !account.isMainAccount;
    const status = account.isMainAccount
      ? '<span class="result-pill warn">当前主账号，本轮跳过</span>'
      : `<span class="result-pill ${account.hasPassword ? 'good' : 'warn'}">${account.hasPassword ? '密码已保存' : '未设置密码'}</span><small class="cell-note">设备：${esc(account.deviceName || '--')}</small>`;
    const enrolling = state.accountFaceEnrolling === account.username;
    const enrollButton = account.isMainAccount ? '' : `<button class="mini-btn" type="button" data-account-enroll="${username}"${running || interacting || mainRunning || !account.facePhotoUsable ? ' disabled' : ''}>${enrolling ? '提交中…' : '录入指定照片'}</button>`;
    return `<tr>
      <td><strong class="cell-primary">${username}</strong></td>
      <td>${esc(account.schoolName)}<small class="cell-note">学校 ID ${esc(account.schoolId)}</small></td>
      <td>${status}</td>
      <td><select class="select-input account-face-select" data-account-face="${username}" aria-label="为账号 ${username} 指定本人照片"${editable ? '' : ' disabled'}>${photoOptions}</select></td>
      <td><div class="account-actions">${enrollButton}<button class="mini-btn" type="button" data-account-delete="${username}"${running || interacting ? ' disabled' : ''}>删除</button></div></td>
    </tr>`;
  }).join('');
  $('accountsBody').querySelectorAll('[data-account-face]').forEach((select) => {
    select.addEventListener('change', () => {
      void assignAccountFace(select.dataset.accountFace, select.value);
    });
  });
  $('accountsBody').querySelectorAll('[data-account-enroll]').forEach((button) => {
    button.addEventListener('click', () => {
      void enrollAccountFace(button.dataset.accountEnroll);
    });
  });
  $('accountsBody').querySelectorAll('[data-account-delete]').forEach((button) => {
    button.addEventListener('click', () => { void deleteAccount(button.dataset.accountDelete); });
  });
}

function batchResultLabel(result) {
  if (result.status === 'succeeded' && result.qualified === true) return '合格';
  if (result.status === 'succeeded') return '已完成';
  if (result.status === 'unqualified' || result.qualified === false) return '不合格';
  if (result.status === 'already_logged_in') return '已经登录过了';
  if (result.status === 'stopped') return '已停止';
  return '失败';
}

function batchResultTone(label) {
  if (label === '合格' || label === '已完成') return 'good';
  if (label === '不合格') return 'bad';
  if (label === '失败') return 'warn';
  return 'muted';
}

function renderBatchStatus() {
  const batch = state.batch || { running: false, completed: 0, total: 0, current: null, results: [] };
  const eligible = batchEligibleAccounts();
  const total = batch.total || eligible.length;
  const running = !!batch.running;
  const stopping = running && !!batch.stopping;
  const mainRunning = !!(state.job && state.job.status === 'running');
  const actionBusy = state.batchActionBusy || !!state.accountFaceEnrolling;
  setOutput('batchTotal', String(total));
  setOutput('batchCompleted', String(batch.completed || 0));
  setOutput('batchCurrent', batch.current || '--');
  const badge = $('batchStateBadge');
  if (stopping) {
    badge.className = 'mini-status warn'; badge.textContent = '正在停止后续';
  } else if (running) {
    badge.className = 'mini-status'; badge.textContent = '执行中';
  } else if (total > 0 && batch.completed >= total && (batch.results || []).length) {
    badge.className = 'mini-status neutral'; badge.textContent = '本轮已结束';
  } else {
    badge.className = 'mini-status neutral'; badge.textContent = '待命';
  }
  let progressText = '尚未开始，先为需要刷脸的账号指定本人照片';
  let percent = 0;
  if (running) {
    const job = batch.currentJob && batch.currentJob.status === 'running' ? batch.currentJob : null;
    const totalPoints = Number(job && job.totalPoints) || 0;
    const donePoints = Number(job && job.progressPoints) || 0;
    percent = totalPoints > 0 ? Math.max(0, Math.min(100, Math.round(donePoints / totalPoints * 100))) : 0;
    const accountName = batch.current || '下一个账号';
    const detail = job ? (job.message || '正在执行') : '正在准备任务';
    progressText = `${accountName} · ${detail}${stopping ? '（当前账号结束后停止，不再继续后续账号）' : ''}`;
  } else if (total > 0 && batch.completed >= total && (batch.results || []).length) {
    percent = 100;
    progressText = `本轮已结束：已处理 ${batch.completed}/${total} 个账号`;
  }
  setOutput('batchProgressText', progressText);
  setOutput('batchProgressPercent', `${percent}%`);
  $('batchProgressBar').style.width = `${percent}%`;
  $('batchProgress').setAttribute('aria-valuenow', String(percent));
  const startButton = $('startBatchButton');
  startButton.disabled = running || mainRunning || actionBusy || eligible.length === 0;
  startButton.textContent = running ? (stopping ? '队列正在收尾' : '批量执行中') : (mainRunning ? '当前有任务在执行' : '开始批量执行');
  $('stopBatchButton').disabled = !running || stopping || actionBusy;
  $('stopBatchButton').textContent = stopping ? '已请求停止后续' : '停止后续账号';
  $('batchAutoEnroll').disabled = running || actionBusy;
  $('batchGender').disabled = running || actionBusy;
  $('addAccountButton').disabled = running || actionBusy;
  ['accountUsername', 'accountPassword', 'accountSchool'].forEach((id) => { $(id).disabled = running || actionBusy; });
  const results = batch.results || [];
  $('batchResults').innerHTML = results.length ? results.map((item) => {
    const label = batchResultLabel(item);
    const tone = batchResultTone(label);
    return `<div class="batch-result"><strong>${esc(item.username)}</strong><span class="result-pill ${tone}">${label}</span><small>${esc(item.message || '学校未返回额外说明')}</small></div>`;
  }).join('') : '<p class="field-hint">还没有执行记录。结果会逐个账号显示，失败原因保留学校返回的原文。</p>';
}

async function addAccount() {
  const username = $('accountUsername').value.trim();
  const password = $('accountPassword').value;
  const schoolId = $('accountSchool').value;
  if (!username) { toast('请输入账号', 'error'); return; }
  if (!password) { toast('请输入账号密码', 'error'); return; }
  if (!schoolId) { toast('请选择学校', 'error'); return; }
  const mainUsername = String((state.config && state.config.username) || '').trim().toLowerCase();
  if (mainUsername && username.toLowerCase() === mainUsername) {
    toast('这个账号是当前登录的主账号，已经登录过了；批量名单只添加其他人的账号', 'info', 4600);
    return;
  }
  try {
    const data = await apiRequest('/api/accounts/add', { method: 'POST', body: { username, password, school_id: schoolId } });
    state.accounts = data.accounts;
    state.batch = data.batch;
    $('accountUsername').value = '';
    $('accountPassword').value = '';
    renderAccounts();
    renderBatchStatus();
    toast('已加入批量名单，并为这个账号分配了独立设备', 'success', 3600);
  } catch (error) {
    toast(`添加账号失败：${error.message}`, 'error');
  }
}

async function deleteAccount(username) {
  if (!confirm(`从批量队列删除账号 ${username}？`)) return;
  try {
    const data = await apiRequest('/api/accounts/delete', { method: 'POST', body: { username } });
    state.accounts = data.accounts;
    state.batch = data.batch;
    renderAccounts();
    renderBatchStatus();
    toast('账号已删除', 'success');
  } catch (error) {
    toast(`删除失败：${error.message}`, 'error');
  }
}

async function assignAccountFace(username, photoId) {
  if (state.batchActionBusy) return;
  state.batchActionBusy = true;
  renderAccounts();
  try {
    const data = await apiRequest('/api/accounts/face', {
      method: 'POST', body: { username, photoId: photoId || null },
    });
    state.accounts = data.accounts;
    state.batch = data.batch || state.batch;
    toast(photoId ? `已为 ${username} 指定唯一可用照片` : `已取消 ${username} 的照片指定`, 'success', 3600);
  } catch (error) {
    toast(`指定照片失败：${error.message}`, 'error', 5200);
  } finally {
    state.batchActionBusy = false;
    renderAccounts();
    renderBatchStatus();
  }
}

async function enrollAccountFace(username) {
  if (state.batchActionBusy || state.accountFaceEnrolling) return;
  if (!confirm(`将 ${username} 指定的那张照片提交给学校用于人脸录入？这会更新该账号在学校端的人脸信息，是否通过由学校决定。`)) return;
  state.accountFaceEnrolling = username;
  renderAccounts();
  renderBatchStatus();
  try {
    const data = await apiRequest('/api/accounts/face/enroll', { method: 'POST', body: { username } });
    toast(data.message || '已提交指定照片的录入，结果以学校为准', 'success', 4600);
  } catch (error) {
    toast(`为 ${username} 提交人脸录入失败：${error.message}`, 'error', 5400);
  } finally {
    state.accountFaceEnrolling = '';
    renderAccounts();
    renderBatchStatus();
  }
}

async function startBatch() {
  if (state.batchActionBusy) return;
  const eligible = batchEligibleAccounts();
  if (!eligible.length) {
    toast('请先添加其他人的批量账号', 'info');
    return;
  }
  if (state.job && state.job.status === 'running') {
    toast('当前有单个任务在执行，请等它结束后再开始批量队列', 'info');
    return;
  }
  const gender = $('batchGender').value;
  const allowFaceEnroll = $('batchAutoEnroll').checked;
  const unassigned = eligible.filter((account) => !account.facePhotoUsable).length;
  const message = [
    `将按名单顺序依次执行 ${eligible.length} 个账号，当前账号自然结束后才会开始下一个。`,
    unassigned ? `其中 ${unassigned} 个账号尚未指定可用人脸照片；若它们的任务需要刷脸，会在创建跑步记录前停止。` : '',
    allowFaceEnroll ? '已开启“未录入时自动提交指定照片”：学校返回未录入的账号会提交它自己的照片，可能更新学校人脸信息。' : '已关闭自动提交录入：未录入的账号不会提交照片，需要你手动录入。',
    '每个账号都会向学校创建真实跑步记录。确认开始？',
  ].filter(Boolean).join('\n\n');
  if (!confirm(message)) return;
  state.batchActionBusy = true;
  renderBatchStatus();
  try {
    const data = await apiRequest('/api/batch/start', {
      method: 'POST', body: { gender, allowFaceEnroll },
    });
    state.batch = data.batch;
    toast('批量队列已启动，将按名单顺序逐个账号执行', 'success', 4200);
  } catch (error) {
    toast(`启动批量队列失败：${error.message}`, 'error', 5200);
  } finally {
    state.batchActionBusy = false;
    renderAccounts();
    renderBatchStatus();
  }
}

async function stopBatch() {
  if (state.batchActionBusy) return;
  state.batchActionBusy = true;
  renderBatchStatus();
  try {
    const data = await apiRequest('/api/batch/stop', { method: 'POST', body: {} });
    state.batch = data.batch;
    toast('已请求停止后续账号：当前账号会继续执行到结束，不会被打断', 'info', 4800);
  } catch (error) {
    toast(`停止批量队列失败：${error.message}`, 'error', 5200);
  } finally {
    state.batchActionBusy = false;
    renderAccounts();
    renderBatchStatus();
  }
}

async function openAccountsPage() {
  activatePage('accounts');
  if (!state.schoolsLoaded) await loadSchoolCatalog();
  populateAccountSchools();
  try {
    const faces = await apiRequest('/api/faces');
    applyFaceData(faces);
  } catch (error) {
    toast(`读取本地人脸照片失败：${error.message}`, 'error', 4600);
  }
  await refreshAccounts();
}

/* ── 人脸核验：本地照片池 + 学校刷脸状态 ───────────────────────── */
function formatFaceBytes(bytes) {
  const value = Number(bytes) || 0;
  if (value >= 1024 * 1024) return `${(value / 1024 / 1024).toFixed(1)} MB`;
  if (value >= 1024) return `${Math.round(value / 1024)} KB`;
  return `${value} B`;
}

function faceMutationsBusy() {
  return !!(state.faceUploading || state.faceOptimizing || state.faceEnrollingId
    || (state.job && state.job.status === 'running')
    || (state.batch && state.batch.running));
}

function facePhotoUsable(photo) {
  const size = Number(photo && photo.size);
  return Number.isFinite(size) && size >= state.faceMinBytes && size <= state.faceMaxBytes;
}

function applyFaceData(data) {
  state.faceItems = Array.isArray(data.faces) ? data.faces : [];
  state.faceCount = Number.isInteger(data.count) ? data.count : state.faceItems.length;
  state.faceUsableCount = Number.isInteger(data.usableCount)
    ? data.usableCount : state.faceItems.filter(facePhotoUsable).length;
  state.faceLimit = Number.isInteger(data.limit) ? data.limit : state.faceLimit;
  state.faceMinBytes = Number.isInteger(data.minBytes) ? data.minBytes : state.faceMinBytes;
  state.faceMaxBytes = Number.isInteger(data.maxBytes) ? data.maxBytes : state.faceMaxBytes;
  renderFacePage();
  renderEligibility();
  renderStartButton();
}

function renderFacePage() {
  const items = state.faceItems || [];
  const legacyItems = items.filter((photo) => !facePhotoUsable(photo));
  setOutput('faceCountBadge', `${items.length} / ${state.faceLimit} 张`);
  $('faceEmpty').hidden = items.length > 0;
  const busy = faceMutationsBusy() || state.faceLoading;
  const atLimit = items.length >= state.faceLimit;
  $('faceUploadButton').disabled = busy || atLimit;
  $('faceFiles').disabled = busy || atLimit;
  $('faceGrid').innerHTML = items.map((photo, index) => {
    const id = esc(photo.id);
    const short = esc(String(photo.id || '').slice(0, 8));
    const enrolling = state.faceEnrollingId === photo.id;
    const usable = facePhotoUsable(photo);
    return `<article class="face-card${usable ? '' : ' unusable'}">
      <div class="face-photo"><img src="/api/faces/image/${encodeURIComponent(photo.id)}" alt="已上传的人脸照片 ${index + 1}" loading="lazy" decoding="async"></div>
      <div class="face-card-copy"><strong>照片 #${short}</strong><small${usable ? '' : ' class="face-card-size-bad"'}>${usable
        ? `${formatFaceBytes(photo.size)} · ${esc(String(photo.uploadedAt || '').slice(0, 10))}`
        : `${formatFaceBytes(photo.size)} · 需压缩到 10–250 KB`}</small></div>
      <div class="face-card-actions">
        <button class="soft-button small" type="button" data-face-action="enroll" data-face-id="${id}" aria-label="将照片 #${short} 提交到学校录入"${busy || enrolling || !usable ? ' disabled' : ''}>${enrolling ? '提交中…' : (usable ? '录入这张' : '需先压缩')}</button>
        <button class="soft-button small face-delete-button" type="button" data-face-action="delete" data-face-id="${id}" aria-label="删除本地照片 #${short}"${busy ? ' disabled' : ''}>删除</button>
      </div>
    </article>`;
  }).join('');
  $('faceError').hidden = !state.faceUploadError;
  $('faceError').textContent = state.faceUploadError || '';
  $('faceUploadStatus').hidden = !state.faceUploadStatus;
  $('faceUploadStatus').textContent = state.faceUploadStatus || '';
  $('faceLegacyWarning').hidden = legacyItems.length === 0;
  if (legacyItems.length) {
    $('faceLegacyText').textContent = `${legacyItems.length} 张照片不在学校要求的 10–250 KB 范围内，刷脸比对时会被跳过；可自动压缩为合规 JPEG。`;
  }
  $('faceOptimizeButton').disabled = busy;
  $('faceOptimizeButton').textContent = state.faceOptimizing ? '正在压缩…' : '自动压缩这些照片';
  const auto = !!(state.config && state.config.faceAutoEnroll);
  $('faceAutoEnroll').checked = auto;
  $('faceAutoEnroll').disabled = busy;
  setOutput('faceAutoStatus', auto ? '自动' : '手动');
  if (atLimit) setOutput('faceUploadHint', '已达到本机照片数量上限；删除不再使用的照片后可继续上传。');
  else setOutput('faceUploadHint', '可一次选择多张；选图后自动压缩到 10–250 KB，每次录入或比对随机选用一张。');
  renderFaceStatus();
}

function renderFaceStatus() {
  const badge = $('faceStatusBadge');
  const button = $('faceRefreshStatus');
  let tone = 'neutral';
  let label = '未检查';
  let title = '打开本页后会读取当前跑区的人脸要求。';
  let detail = '登录后点击“检查当前跑区状态”，可查看是否已录入或仍在审核中。';
  const loggedIn = !!(state.config && state.config.username && state.config.passwordConfigured);
  if (state.faceStatusError) {
    tone = 'bad'; label = '检查失败';
    title = '暂时无法读取学校人脸状态';
    detail = state.faceStatusError;
  } else if (state.faceStatusLoading) {
    label = '检查中';
    title = '正在向学校服务端确认当前跑区状态…';
    detail = '不会修改账号资料，也不会提交照片。';
  } else if (state.faceStatus) {
    const info = state.faceStatus;
    if (!info.required) {
      tone = 'neutral'; label = '无需核验';
      title = '当前跑区无需人脸核验';
      detail = info.taskName ? `当前任务：${info.taskName}。直接按普通流程执行即可。` : '服务端未将该跑区标记为刷脸跑区。';
    } else if (info.status === 'Y') {
      if (state.faceEnrollmentStale) {
        label = '底照待更新'; tone = 'warn';
        title = '本机照片已更换，学校底照还是之前那张';
        detail = '请在当前照片上点“录入这张”重新提交，等状态恢复为“已录入”后再开始跑步。';
      } else {
        label = '已录入'; tone = 'ok';
        title = '当前账号已完成人脸录入';
        detail = `跑区：${info.runArea}。开跑后会在服务端下发的抽查点逐次比对，结果以学校返回为准。`;
      }
    } else if (info.status === 'N1') {
      tone = 'warn'; label = '审核中';
      title = '学校正在审核人脸信息';
      detail = '审核完成前无法进行刷脸跑步；请稍后再检查，程序不会绕过审核。';
    } else if (info.status === 'N' || info.status === 'N0') {
      tone = 'warn'; label = info.status === 'N0' ? '认证失败' : '未录入';
      title = info.status === 'N0' ? '此前的人脸认证未通过' : '当前账号尚未录入人脸';
      detail = state.config && state.config.faceAutoEnroll
        ? '自动录入已开启：执行刷脸跑区前会使用随机一张照片提交录入；也可现在手动录入。'
        : '自动录入已关闭：请在下方照片上点“录入这张”，或在开跑前开启自动录入。';
    } else {
      tone = 'bad'; label = '状态未知';
      title = '学校返回了无法识别的人脸状态';
      detail = `状态值：${info.status || '空'}。为避免误判，程序不会自动开始刷脸跑步。`;
    }
  } else if (!loggedIn) {
    title = '请先登录账号再检查';
    detail = '当前账号或密码尚未配置；人脸状态必须由学校服务端查询。';
  }
  badge.className = `mini-status ${tone}`;
  badge.textContent = label;
  $('faceStatusTitle').textContent = title;
  $('faceStatusDetail').textContent = detail;
  button.disabled = state.faceStatusLoading || !loggedIn;
  button.textContent = state.faceStatusLoading ? '正在检查…' : '检查当前跑区状态';
}

async function loadFaces(showError = true) {
  if (state.faceLoading) return;
  state.faceLoading = true;
  renderFacePage();
  try {
    const data = await apiRequest('/api/faces');
    state.faceUploadError = '';
    applyFaceData(data);
  } catch (error) {
    state.faceUploadError = `读取本地照片失败：${error.message}`;
    if (showError) toast(state.faceUploadError, 'error');
  } finally {
    state.faceLoading = false;
    renderFacePage();
  }
}

function readFileAsDataURL(file) {
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => resolve(String(reader.result || ''));
    reader.onerror = () => reject(reader.error || new Error('读取文件失败'));
    reader.readAsDataURL(file);
  });
}

function loadFaceImage(blob) {
  if (window.createImageBitmap) {
    return window.createImageBitmap(blob, { imageOrientation: 'from-image' }).catch(() => loadFaceImageElement(blob));
  }
  return loadFaceImageElement(blob);
}

function loadFaceImageElement(blob) {
  return new Promise((resolve, reject) => {
    const url = URL.createObjectURL(blob);
    const image = new Image();
    image.onload = () => { URL.revokeObjectURL(url); resolve(image); };
    image.onerror = () => { URL.revokeObjectURL(url); reject(new Error('无法读取图片，请确认是有效的 JPG 或 PNG')); };
    image.src = url;
  });
}

function canvasJpegBlob(canvas, quality) {
  return new Promise((resolve, reject) => {
    canvas.toBlob((blob) => {
      if (blob) resolve(blob);
      else reject(new Error('浏览器无法压缩这张图片'));
    }, 'image/jpeg', quality);
  });
}

async function compressFaceBlob(source) {
  const image = await loadFaceImage(source);
  const width = image.naturalWidth || image.width || 0;
  const height = image.naturalHeight || image.height || 0;
  if (!width || !height) throw new Error('图片尺寸无效');
  const longSide = Math.max(width, height);
  const tooSmall = source.size < state.faceMinBytes;
  const baseLong = tooSmall ? Math.max(longSide, 1280) : longSide;
  const canvas = document.createElement('canvas');
  const context = canvas.getContext('2d');
  for (const maxSide of [1600, 1280, 1024, 800, 640, 480]) {
    const targetLong = Math.min(baseLong, maxSide);
    if (targetLong < 1) continue;
    const scale = targetLong / longSide;
    canvas.width = Math.max(1, Math.round(width * scale));
    canvas.height = Math.max(1, Math.round(height * scale));
    context.fillStyle = '#ffffff';
    context.fillRect(0, 0, canvas.width, canvas.height);
    context.drawImage(image, 0, 0, canvas.width, canvas.height);
    for (const quality of [0.93, 0.88, 0.82, 0.76, 0.7, 0.64, 0.58, 0.52, 0.46, 0.4, 0.34, 0.28]) {
      const blob = await canvasJpegBlob(canvas, quality);
      if (blob.size > state.faceMaxBytes) continue;
      if (blob.size < state.faceMinBytes) break;
      return blob;
    }
  }
  throw new Error(`压缩后仍无法落在学校要求的 ${formatFaceBytes(state.faceMinBytes)}–${formatFaceBytes(state.faceMaxBytes)} 范围内，请换一张清晰照片`);
}

async function prepareFaceFile(file) {
  if (file.size > state.faceSourceMaxBytes) {
    throw new Error(`原图超过 ${formatFaceBytes(state.faceSourceMaxBytes)}，请先换成较小的照片`);
  }
  if (file.size >= state.faceMinBytes && file.size <= state.faceMaxBytes) {
    return { dataUrl: await readFileAsDataURL(file), compressed: false };
  }
  const compressed = await compressFaceBlob(file);
  return { dataUrl: await readFileAsDataURL(compressed), compressed: true, size: compressed.size };
}

async function uploadFaces(fileList) {
  const files = Array.from(fileList || []);
  if (!files.length || state.faceUploading) return;
  if (state.job && state.job.status === 'running') {
    toast('任务执行期间不能修改人脸照片', 'info');
    return;
  }
  state.faceUploading = true;
  state.faceUploadError = '';
  state.faceUploadStatus = '';
  let added = 0;
  let duplicate = 0;
  let compressed = 0;
  const errors = [];
  try {
    for (let index = 0; index < files.length; index += 1) {
      const file = files[index];
      state.faceUploadStatus = `正在处理 ${index + 1}/${files.length}：${file.name}`;
      renderFacePage();
      let prepared;
      try {
        prepared = await prepareFaceFile(file);
      } catch (error) {
        errors.push(`${file.name}：${error.message}`);
        continue;
      }
      try {
        const result = await apiRequest('/api/faces', { method: 'POST', body: { data: prepared.dataUrl } });
        applyFaceData(result);
        if (result.added) {
          added += 1;
          if (prepared.compressed) compressed += 1;
        }
        else duplicate += 1;
      } catch (error) {
        errors.push(`${file.name}：${error.message}`);
        if (error.code === 'busy') break;
      }
    }
  } finally {
    state.faceUploading = false;
    const parts = [`新增 ${added} 张`];
    if (compressed) parts.push(`其中 ${compressed} 张已自动压缩`);
    if (duplicate) parts.push(`已存在 ${duplicate} 张`);
    if (errors.length) parts.push(`未添加 ${errors.length} 张`);
    state.faceUploadStatus = `上传结束：${parts.join('，')}`;
    state.faceUploadError = errors.slice(0, 3).join('；');
    renderFacePage();
    renderEligibility();
    renderStartButton();
  }
  if (errors.length) toast(`部分照片未添加：${errors[0]}`, 'error', 5200);
  else if (added) toast(`已添加 ${added} 张本地照片${compressed ? `（${compressed} 张已压缩）` : ''}`, 'success');
  else if (duplicate) toast('照片已存在，未重复保存', 'info');
}

async function deleteFace(photoId) {
  if (!confirm('从本机删除这张照片？已经提交到学校的人脸信息不会因此删除。')) return;
  try {
    const data = await apiRequest('/api/faces/delete', { method: 'POST', body: { id: photoId } });
    state.faceUploadStatus = '';
    state.faceUploadError = '';
    applyFaceData(data);
    toast('本地照片已删除', 'success');
  } catch (error) {
    toast(`删除失败：${error.message}`, 'error');
  }
}

async function optimizeStoredFaces() {
  if (state.faceOptimizing) return;
  const targets = (state.faceItems || []).filter((photo) => !facePhotoUsable(photo));
  if (!targets.length) return;
  if (state.job && state.job.status === 'running') {
    toast('任务执行期间不能修改人脸照片', 'info');
    return;
  }
  state.faceOptimizing = true;
  state.faceUploadError = '';
  state.faceUploadStatus = '';
  let converted = 0;
  const errors = [];
  try {
    for (let index = 0; index < targets.length; index += 1) {
      const photo = targets[index];
      const short = String(photo.id || '').slice(0, 8);
      state.faceUploadStatus = `正在压缩 ${index + 1}/${targets.length}：照片 #${short}`;
      renderFacePage();
      let compressed;
      try {
        const response = await fetch(`/api/faces/image/${encodeURIComponent(photo.id)}`);
        if (!response.ok) throw new Error('读取本地照片失败');
        compressed = await compressFaceBlob(await response.blob());
      } catch (error) {
        errors.push(`照片 #${short}：${error.message}`);
        continue;
      }
      try {
        const dataUrl = await readFileAsDataURL(compressed);
        const added = await apiRequest('/api/faces', { method: 'POST', body: { data: dataUrl } });
        applyFaceData(added);
        const removed = await apiRequest('/api/faces/delete', { method: 'POST', body: { id: photo.id } });
        state.faceUploadStatus = '';
        applyFaceData(removed);
        converted += 1;
      } catch (error) {
        errors.push(`照片 #${short}：${error.message}`);
        if (error.code === 'busy') break;
      }
    }
  } finally {
    state.faceOptimizing = false;
    state.faceUploadStatus = `优化结束：已压缩 ${converted} 张${errors.length ? `，${errors.length} 张未处理` : ''}`;
    state.faceUploadError = errors.slice(0, 3).join('；');
    renderFacePage();
    renderEligibility();
    renderStartButton();
  }
  if (errors.length) toast(`部分照片未能压缩：${errors[0]}`, 'error', 5200);
  else if (converted) toast(`已压缩并替换 ${converted} 张照片`, 'success');
}

async function enrollFace(photoId) {
  if (state.faceEnrollingId) return;
  if (!state.config || !state.config.username || !state.config.passwordConfigured) {
    toast('请先登录账号再提交人脸录入', 'error');
    openSettings();
    return;
  }
  if (!confirm('将这张照片提交给学校服务端用于人脸录入？这会更新学校侧的人脸信息。')) return;
  state.faceEnrollingId = photoId;
  renderFacePage();
  let submitted = false;
  try {
    const data = await apiRequest('/api/faces/enroll', { method: 'POST', body: { id: photoId } });
    submitted = true;
    toast(data.message || '已提交人脸录入', 'success', 4200);
  } catch (error) {
    toast(`提交录入失败：${error.message}`, 'error', 5200);
  } finally {
    state.faceEnrollingId = null;
    renderFacePage();
  }
  if (submitted) await refreshFaceStatus(true);
}

async function toggleFaceAutoEnroll(enabled) {
  try {
    const data = await apiRequest('/api/faces/settings', { method: 'POST', body: { autoEnroll: enabled } });
    state.config = data.config;
    toast(enabled ? '已开启未录入时自动提交录入' : '已关闭自动录入，可手动选择照片录入', 'success');
  } catch (error) {
    toast(`保存录入策略失败：${error.message}`, 'error');
  } finally {
    renderFacePage();
  }
}

async function refreshFaceStatus(silent = false) {
  if (state.faceStatusLoading) return;
  if (!state.config || !state.config.username || !state.config.passwordConfigured) {
    if (!silent) toast('请先登录账号再检查人脸状态', 'error');
    renderFaceStatus();
    return;
  }
  state.faceStatusLoading = true;
  state.faceStatusError = '';
  renderFaceStatus();
  try {
    state.faceStatus = await apiRequest('/api/faces/status');
  } catch (error) {
    state.faceStatus = null;
    state.faceStatusError = error.message;
    if (!silent) toast(`检查人脸状态失败：${error.message}`, 'error');
  } finally {
    state.faceStatusLoading = false;
    renderFaceStatus();
  }
}

async function openFacePage() {
  activatePage('face');
  state.faceUploadError = '';
  renderFacePage();
  await loadFaces(false);
  if (state.config && state.config.username && state.config.passwordConfigured) {
    void refreshFaceStatus(true);
  } else {
    renderFaceStatus();
  }
}

function handleSidePage(page) {
  if (page === 'run') closeSettings();
  else if (page === 'settings') openSettings();
  else if (page === 'customroute') openCustomRoutePage();
  else if (page === 'history') openHistoryPage();
  else if (page === 'schedule') openSchedulePage();
  else if (page === 'accounts') void openAccountsPage();
  else if (page === 'face') void openFacePage();
}

function bindSettings() {
  $('openSettings').addEventListener('click', openSettings);
  $('closeSettings').addEventListener('click', closeSettings);
  document.querySelectorAll('.side-item[data-page]').forEach((item) => {
    item.addEventListener('click', () => handleSidePage(item.dataset.page));
  });
  document.querySelectorAll('[data-close-page]').forEach((button) => {
    button.addEventListener('click', closeSettings);
  });
  $('saveLoginButton').addEventListener('click', () => { void saveAndLogin(); });
  $('randomDeviceButton').addEventListener('click', () => { void randomizeDevice(); });
  $('autoDeviceSwitch').addEventListener('change', () => { void toggleAutoDevice(); });
  $('schoolSelector').addEventListener('click', () => { void openSchoolPicker(); });
  $('closeSchoolPicker').addEventListener('click', closeSchoolPicker);
  $('schoolPickerBackdrop').addEventListener('click', closeSchoolPicker);
  $('schoolSearch').addEventListener('input', renderSchoolPicker);
  $('schoolPicker').addEventListener('keydown', (event) => {
    if (event.key !== 'Tab') return;
    const focusable = [...$('schoolPicker').querySelectorAll('button:not(:disabled), input:not(:disabled)')]
      .filter((node) => node.offsetParent !== null);
    if (!focusable.length) return;
    const first = focusable[0];
    const last = focusable[focusable.length - 1];
    if (event.shiftKey && document.activeElement === first) {
      event.preventDefault();
      last.focus();
    } else if (!event.shiftKey && document.activeElement === last) {
      event.preventDefault();
      first.focus();
    }
  });
  document.querySelectorAll('#genderSegmented button').forEach((button) => {
    button.addEventListener('click', () => { void setGender(button.dataset.gender); });
  });
  $('saveAmapButton').addEventListener('click', () => { void saveAmapKey(false); });
  $('clearAmapButton').addEventListener('click', () => { void saveAmapKey(true); });
  $('refreshHistory').addEventListener('click', () => { void refreshHistory(); });
  $('compareHistory').addEventListener('click', compareSelectedHistory);
  document.querySelectorAll('[data-history-tab]').forEach((button) => {
    button.addEventListener('click', () => setHistoryTab(button.dataset.historyTab));
  });
  $('refreshRemoteHistory').addEventListener('click', () => { void refreshRemoteHistory(); });
  $('startReplayButton').addEventListener('click', () => { void startReplay(); });
  $('logToggle').addEventListener('click', () => setLogExpanded(!state.logExpanded));
  $('showNetworkLogs').addEventListener('change', (event) => {
    setShowNetworkLogs(event.target.checked);
  });
  $('logBackdrop').addEventListener('click', () => setLogExpanded(false));
  $('customPreviewMap').addEventListener('click', addCustomWaypoint);
  $('customUndoPoint').addEventListener('click', undoCustomWaypoint);
  $('customClearPoints').addEventListener('click', clearCustomWaypoints);
  $('saveCustomRoute').addEventListener('click', () => { void applyCustomRoute(); });
  $('resetCustomRoute').addEventListener('click', () => { void resetCustomRouteToDefault(); });
  $('customIncludeCheckpoints').addEventListener('change', (event) => {
    const design = state.customDesign;
    if (!design || state.customSaving || state.customResetting
        || (state.job && state.job.status === 'running')) {
      event.target.checked = !!design?.includeCheckpoints;
      return;
    }
    design.includeCheckpoints = !!event.target.checked;
    state.customError = '';
    markCustomDirty();
    renderCustomRoutePage();
  });
  document.querySelectorAll('#customRouteSource [data-custom-source]').forEach((button) => {
    button.addEventListener('click', () => {
      const design = state.customDesign;
      if (!design || state.customSaving || state.customResetting || (state.job && state.job.status === 'running')) return;
      const source = button.dataset.customSource === 'amap' ? 'amap' : 'local';
      if (design.source === source) return;
      design.source = source;
      state.customError = '';
      markCustomDirty();
      renderCustomRoutePage();
      if (state.config && state.config.amapKeyConfigured) {
        void ensureCustomMap();
      }
    });
  });
  $('goRunFromCustom').addEventListener('click', () => { activatePage('run'); renderAll(); });
  $('goCustomRoute').addEventListener('click', openCustomRoutePage);
  document.querySelectorAll('#scheduleDays button').forEach((button) => {
    button.addEventListener('click', () => button.classList.toggle('active'));
  });
  document.querySelectorAll('#scheduleMode button').forEach((button) => {
    button.addEventListener('click', () => setScheduleMode(button.dataset.scheduleMode));
  });
  $('scheduleUseWindow').addEventListener('change', syncScheduleWindowField);
  $('scheduleHistorySelectAll').addEventListener('click', () => {
    const records = state.remoteHistory.records || [];
    state.scheduleHistorySelected = new Set(records.slice(0, SCHEDULE_HISTORY_LIMIT).map((record) => record.id));
    populateScheduleHistoryOptions();
    if (records.length > SCHEDULE_HISTORY_LIMIT) {
      toast(`历史记录较多，已先选择前 ${SCHEDULE_HISTORY_LIMIT} 条（上限）`, 'info', 3800);
    }
  });
  $('scheduleHistoryClear').addEventListener('click', () => {
    state.scheduleHistorySelected = new Set();
    populateScheduleHistoryOptions();
  });
  $('refreshScheduleHistory').addEventListener('click', () => { void refreshScheduleHistory(); });
  $('runScheduleNow').addEventListener('click', () => { void runScheduleNow(); });
  $('saveSchedule').addEventListener('click', () => { void saveSchedule(); });
  $('addAccountButton').addEventListener('click', () => { void addAccount(); });
  $('startBatchButton').addEventListener('click', () => { void startBatch(); });
  $('stopBatchButton').addEventListener('click', () => { void stopBatch(); });
  $('accountSchool').addEventListener('focus', populateAccountSchools, { once: true });
  $('faceUploadButton').addEventListener('click', () => {
    if (!$('faceUploadButton').disabled) $('faceFiles').click();
  });
  $('faceFiles').addEventListener('change', (event) => {
    const files = Array.from(event.target.files || []);
    event.target.value = '';
    if (files.length) void uploadFaces(files);
  });
  $('faceGrid').addEventListener('click', (event) => {
    const button = event.target.closest('button[data-face-action]');
    if (!button || button.disabled) return;
    const photoId = button.dataset.faceId;
    if (button.dataset.faceAction === 'enroll') void enrollFace(photoId);
    else if (button.dataset.faceAction === 'delete') void deleteFace(photoId);
  });
  $('faceOptimizeButton').addEventListener('click', () => { void optimizeStoredFaces(); });
  $('faceRefreshStatus').addEventListener('click', () => { void refreshFaceStatus(false); });
  $('faceAutoEnroll').addEventListener('change', (event) => {
    void toggleFaceAutoEnroll(event.target.checked);
  });
  document.addEventListener('keydown', (event) => {
    if (event.key !== 'Escape') return;
    if (state.noticeOpen) closeNotice();
    else if ($('schoolPicker').classList.contains('open')) closeSchoolPicker();
    else if (state.logExpanded) setLogExpanded(false);
    else if (state.activePage !== 'run') closeSettings();
  });
}

async function init() {
  bindControls();
  bindSettings();
  bindNotice();
  try {
    state.showNetworkLogs = window.localStorage.getItem(LOG_NETWORK_STORAGE_KEY) === '1';
  } catch (_error) { /* 本地存储不可用时保持默认，不展示网络原始报文。 */ }
  applyLogNetworkPreference();
  openNotice();
  void loadSchoolCatalog();
  try {
    const data = await apiRequest('/api/state');
    applyServerState(data);
    state.online = true;
    applyControls();
    if (state.plan) {
      state.planStatus = 'ready';
      setSync('ready', '已同步');
      state.draft = clone(state.config.run);
      applyControls();
      renderAll();
      if (state.job && state.job.status === 'succeeded') schedulePlan(0, false);
    } else if (state.config && state.config.username && state.config.passwordConfigured) {
      setSync('saving', '更新预览');
      schedulePlan(0, false);
    } else {
      state.planStatus = 'idle';
      setSync('ready', '待配置');
      renderAll();
    }
  } catch (error) {
    state.online = false;
    state.planStatus = 'error';
    state.planError = error.message || '无法连接本地工作台';
    state.planErrorCode = error.code || 'network_error';
    setSync('error', '连接失败');
    renderAll();
    toast(state.planError, 'error', 4500);
  }
  state.pollTimer = window.setTimeout(() => { void poll(); }, 450);
}

void init();

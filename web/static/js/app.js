/* ── Helpers ───────────────────────────────────────────────────────────────── */
const $ = (sel, ctx = document) => ctx.querySelector(sel);
const $$ = (sel, ctx = document) => [...ctx.querySelectorAll(sel)];
function apiFetch(path, options = {}) {
  const headers = new Headers(options.headers);
  headers.set('X-CSRF-Token', $('meta[name="csrf-token"]').content);
  return fetch(path, { ...options, headers });
}
const esc = s => String(s ?? '').replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;').replace(/"/g,'&quot;');

let syncing = false;
const boardSession = $('[data-board-session]');
const boardIdle = () => !movingCard && !draggedCard && !savingColumnOrder && !hasDirtyForms() && !$('dialog[open], [aria-busy="true"], #task-workspace:not([hidden]), #board-filters:not([hidden])') &&
  !document.activeElement?.matches('input, textarea, select');
async function syncBoard() {
  if (syncing || document.hidden || !boardIdle()) return;
  syncing = true;
  try {
    const response = await apiFetch(`/api/boards/${ACTIVE_BOARD_ID}/sync${location.search}`);
    if (response.status === 401) {
      if (boardSession.hidden) {
        showReauth(boardSession, taskText(' под тем же аккаунтом, затем вернитесь на доску.', ' with the same account, then return to the board.'));
        boardSession.hidden = false;
      }
      return;
    }
    if (response.status === 404) { if (boardIdle()) location.assign('/'); return; }
    if (!response.ok) return;
    const state = await response.json();
    if ((!boardSession.hidden || state.signature !== BOARD_SIGNATURE || state.can_edit === READONLY) && boardIdle()) {
      saveWorkspacePosition();
      location.reload();
    }
  } catch {
    // A disconnected board stays usable; the next poll retries.
  } finally {
    syncing = false;
  }
}
setInterval(syncBoard, 20000);
window.addEventListener('focus', syncBoard);
document.addEventListener('visibilitychange', syncBoard);

const filterToggle = $('#board-filter-toggle');
const filterPanel = $('#board-filters');
filterToggle.addEventListener('click', () => {
  const open = filterPanel.hidden;
  filterToggle.setAttribute('aria-expanded', String(open));
  filterPanel.hidden = !open;
});
for (const element of [filterToggle, filterPanel]) {
  element.addEventListener('keydown', event => {
    if (event.key !== 'Escape' || event.defaultPrevented || filterPanel.hidden) return;
    event.preventDefault();
    filterToggle.click();
    filterToggle.focus();
  });
}
$('.board-people-links a[aria-current]:not(:first-child)')?.scrollIntoView({block: 'nearest', inline: 'nearest', container: 'nearest'});

/* ── Custom confirm dialog ─────────────────────────────────────────────────── */
function bindBoardDialog(dialog, ...buttons) {
  const dismiss = () => {
    if (!dialog.open || !canDiscard(dialog)) return false;
    dialog.close();
    return true;
  };
  for (const button of buttons) button.addEventListener('click', dismiss);
  dialog.addEventListener('cancel', event => { event.preventDefault(); dismiss(); });
  dialog.addEventListener('click', event => {
    if (event.target !== dialog) return;
    const {left, right, top, bottom} = dialog.getBoundingClientRect();
    if (event.clientX < left || event.clientX > right || event.clientY < top || event.clientY > bottom) dismiss();
  });
  return dismiss;
}

const confirmDialog  = document.getElementById('confirm-dialog');
const confirmMsg     = document.getElementById('confirm-msg');
const confirmOkBtn   = document.getElementById('confirm-ok');
const confirmCancel  = document.getElementById('confirm-cancel');
let _confirmResolve  = null;

function showConfirm(trigger, title, message, onOk, label = T.delete || 'Delete') {
  $('#confirm-title').textContent = title;
  confirmMsg.textContent = message;
  confirmOkBtn.textContent = label;
  _confirmResolve = onOk;
  trigger.focus({preventScroll: true});
  confirmDialog.showModal();
}
const closeConfirm = bindBoardDialog(confirmDialog, confirmCancel);
confirmOkBtn.addEventListener('click', () => { const fn = _confirmResolve; closeConfirm(); fn?.(); });
confirmDialog.addEventListener('close', () => { if (!confirmDialog.open) _confirmResolve = null; });

/* ── Toast notification ────────────────────────────────────────────────────── */
function showToast(msg, type = 'info') {
  const t = document.createElement('div');
  t.className = `toast toast-${type}`;
  t.setAttribute('role', type === 'error' ? 'alert' : 'status');
  t.textContent = msg;
  document.body.appendChild(t);
  requestAnimationFrame(() => t.classList.add('toast-visible'));
  setTimeout(() => {
    t.classList.remove('toast-visible');
    setTimeout(() => t.remove(), 300);
  }, 3000);
}

async function boardMutation(container, button, path, options, saved) {
  if (container.getAttribute('aria-busy') === 'true' || button.disabled) return;
  const status = $('[data-form-status]', container);
  const reportError = message => {
    if (container instanceof HTMLDialogElement && status) status.textContent = message;
    else showToast(message, 'error');
  };
  setFormBusy(container, button, true);
  try {
    if (container.dataset.reauth && !await refreshFormSession()) { showReauth(status); return; }
    delete container.dataset.reauth;
    const response = await apiFetch(path, options);
    if (!response.ok) {
      const error = await response.json().catch(() => ({}));
      if ((response.status === 401 || error.error === 'Invalid CSRF token') && status) {
        container.dataset.reauth = '1';
        showReauth(status);
      } else reportError({invalid_template: T.templateInvalid, template_name_taken: T.templateNameTaken}[error.error] || error.error || T.taskSaveError);
      return;
    }
    const data = await response.json();
    if (status) status.textContent = '';
    setFormBusy(container, button, false);
    saved(data);
  } catch {
    reportError(T.taskSaveError);
  } finally {
    setFormBusy(container, button, false);
  }
}

/* ── Date helpers ──────────────────────────────────────────────────────────── */
/** 'YYYY-MM-DD HH:MM' → 'DD.MM.YYYY HH:MM' for display */
function fmtDeadline(iso) {
  if (!iso) return '';
  const m = iso.match(/^(\d{4})-(\d{2})-(\d{2})(?:[ T](\d{2}:\d{2}))?/);
  if (!m) return iso;
  return `${m[3]}.${m[2]}.${m[1]} ${m[4] || '23:59'}`;
}

/* ── Task Modal ────────────────────────────────────────────────────────────── */
const taskModal    = $('#task-modal');
const fId          = $('#modal-task-id');
const fTitle       = $('#f-title');
const fDesc        = $('#f-desc');
const fBoard       = $('#f-board');
const boardStatus  = $('#f-board-status');
const fDepartment  = $('#f-department');
const fAssignee    = $('#f-assignee');
const fCoAssignees = $('#f-co-assignees');
const fColumn      = $('#f-column');
const fPriority    = $('#f-priority');
const fDeadline    = $('#task-form [data-deadline-fields]');
const fPlanned     = $('#f-planned-start');
const fWorkKind    = $('#f-work-kind');
const fNewPlan     = $('#f-new-plan');
const fTagSelect   = $('#f-tag-select');
const tagPickerSel = $('#tag-picker-selected');
const modalTitleEl = $('#modal-title-text');
const saveTaskBtn  = $('#modal-save');
const taskError    = $('#task-error');
const activeTaskFields = {columns: COLUMNS_DATA, assignees: ASSIGNEES, tags: TAGS, departments: DEPARTMENTS};
let editorBoard = ACTIVE_BOARD_ID, taskFields = activeTaskFields, taskFieldsRequest;

/* ── Tag picker state ─────────────────────────────────────────────────────── */
let selectedTagIds = [];

function renderSelectedTags() {
  tagPickerSel.innerHTML = '';
  selectedTagIds.forEach(id => {
    const tag = taskFields.tags.find(t => t.id === id);
    if (!tag) return;
    const pill = document.createElement('span');
    pill.className = 'tag-picker-pill';
    pill.style.setProperty('--tc', tag.color);
    const remove = Object.assign(document.createElement('button'), {type: 'button', className: 'tag-picker-pill-x', textContent: '×'});
    remove.dataset.tagId = id;
    remove.setAttribute('aria-label', `${taskText('Убрать метку', 'Remove tag')}: ${tag.name}`);
    pill.append(tag.name, remove);
    tagPickerSel.appendChild(pill);
  });
  // hide already-selected tags from dropdown
  $$('#f-tag-select option').forEach(opt => {
    if (!opt.value) return; // placeholder
    opt.disabled = opt.hidden = selectedTagIds.includes(Number(opt.value));
  });
}

tagPickerSel?.addEventListener('click', e => {
  const x = e.target.closest('.tag-picker-pill-x');
  if (!x || taskModal.getAttribute('aria-busy') === 'true') return;
  const id = parseInt(x.dataset.tagId);
  selectedTagIds = selectedTagIds.filter(t => t !== id);
  renderSelectedTags();
  fTagSelect.focus();
});

fTagSelect?.addEventListener('change', () => {
  const val = parseInt(fTagSelect.value);
  if (!val || selectedTagIds.includes(val)) { fTagSelect.value = ''; return; }
  selectedTagIds.push(val);
  fTagSelect.value = '';
  renderSelectedTags();
});

function renderAssignees(existing = []) {
  const editing = Boolean(fId.value);
  const department = editing ? undefined : taskFields.departments[fDepartment.value];
  const assignees = department ? department.staff : taskFields.assignees;
  fAssignee.replaceChildren(new Option(department ? T.assignToLead : T.unassigned, ''));
  if (Object.hasOwn(assignees, CURRENT_USER_ID)) fAssignee.add(new Option(T.me, CURRENT_USER_ID));
  for (const [id, label] of Object.entries(assignees).sort(([, a], [, b]) => a.localeCompare(b, LANG))) {
    if (id !== String(CURRENT_USER_ID)) fAssignee.add(new Option(label, id));
  }
  const primary = existing.find(a => a.role === 'primary');
  if (primary) {
    if (!assignees[primary.user_id]) fAssignee.add(Object.assign(new Option(primary.name, primary.user_id), {disabled: true}));
    fAssignee.value = primary.user_id;
  }
  const people = new Map([...fAssignee.options].filter(option => option.value && !option.disabled).map(option => [Number(option.value), option.text]));
  const previous = new Set(existing.filter(a => a.role === 'co').map(a => a.user_id));
  for (const a of existing) if (a.role === 'co' && !people.has(a.user_id)) people.set(a.user_id, a.name);
  $('.assignee-options', fCoAssignees).replaceChildren(...[...people].map(([id, name]) => {
    const label = document.createElement('label');
    label.append(Object.assign(document.createElement('input'), {type: 'checkbox', value: id, checked: previous.has(id)}), ` ${name}`);
    return label;
  }));
  updateCoAssignees();
}

function updateCoAssignees() {
  const selected = Number(fAssignee.value) || taskFields.departments[fDepartment.value]?.lead_id;
  let count = 0;
  for (const input of fCoAssignees.querySelectorAll('input')) {
    input.disabled = Number(input.value) === selected;
    if (input.disabled) input.checked = false;
    if (input.checked) count++;
  }
  $('summary span', fCoAssignees).textContent = count ? `(${count})` : '';
  if (!fId.value) {
    const target = $('[data-estimate-people]', fNewPlan);
    const previous = new Map([...target.children].map(field => [field.dataset.user, field]));
    const primaryName = fAssignee.value ? fAssignee.selectedOptions[0].text : taskFields.departments[fDepartment.value]?.staff[selected];
    const people = selected ? [[selected, primaryName], ...[...fCoAssignees.querySelectorAll('input:checked')].map(field => [field.value, field.parentElement.textContent.trim()])] :
      [['', taskText('Общий план', 'General estimate')]];
    target.replaceChildren(...people.map(([id, name]) => {
      const field = previous.get(String(id)) || $('template', fNewPlan).content.firstElementChild.cloneNode(true);
      field.dataset.user = id;
      field.querySelector('legend').textContent = name;
      return field;
    }));
  }
}

function renderTaskFields(columnId) {
  const columns = taskFields.columns;
  fColumn.replaceChildren(...columns.map(column => new Option(column.name, column.id)));
  fColumn.value = columnId ?? (columns.find(column => column.key === 'todo') || columns[0])?.id ?? '';
  fDepartment.replaceChildren(new Option(taskText('Без маршрутизации', 'No routing'), ''),
    ...Object.entries(taskFields.departments).map(([id, department]) => new Option(department.name, id)));
  fTagSelect.replaceChildren(new Option(taskText('Добавить метку', 'Add tag'), ''),
    ...taskFields.tags.map(tag => new Option(tag.name, tag.id)));
  fColumn.disabled = false;
  $('#f-routed-status').hidden = true;
}

fBoard?.addEventListener('change', async () => {
  const target = Number(fBoard.value);
  const submitters = $$('button[type=submit]', taskModal);
  const markPending = pending => {
    for (const button of submitters) button.disabled = pending;
    if (pending) fBoard.setAttribute('aria-busy', 'true');
    else fBoard.removeAttribute('aria-busy');
  };
  taskFieldsRequest?.abort();
  const controller = new AbortController();
  taskFieldsRequest = controller;
  if (target === editorBoard) { markPending(false); boardStatus.textContent = ''; return; }
  const draft = taskDraft();
  const children = $$('[data-draft-list="subtask"] [data-draft-row]', taskContents);
  const columns = taskFields.columns;
  if ((draft.department || draft.assignee_id || draft.co_assignee_ids.length || draft.tag_ids.length ||
      draft.column_id !== (columns.find(column => column.key === 'todo') || columns[0])?.id ||
      draft.estimates.general_minutes !== null || draft.estimates.people.some(person => person.planned_minutes !== null) ||
      children.some(row => $('[name=assignee_id]', row).value || $('[name=column_id]', row).value)) && !window.confirm(taskText(
    'Сменить доску и сбросить назначения, статусы, метки и план основной задачи? Остальные поля сохранятся.',
    'Change board and reset assignments, statuses, tags and the main task estimate? Other fields stay.'))) {
    fBoard.value = editorBoard;
    markPending(false);
    boardStatus.textContent = '';
    return;
  }
  markPending(true);
  boardStatus.textContent = taskText('Загружаем настройки доски…', 'Loading board fields…');
  try {
    const response = target === ACTIVE_BOARD_ID ? null : await fetch(`/api/boards/${target}/task-fields`, {signal: controller.signal});
    if (response && !response.ok) throw new Error(response.status);
    const fields = response ? await response.json() : activeTaskFields;
    if (controller.signal.aborted) return;
    taskFields = fields;
    editorBoard = target;
    renderTaskFields();
    selectedTagIds = [];
    renderSelectedTags();
    $('[data-estimate-people]', fNewPlan).replaceChildren();
    for (const row of children) {
      $('[name=assignee_id]', row).value = '';
      $('[name=column_id]', row).value = '';
    }
    renderAssignees();
    syncChildAssignees();
    boardStatus.textContent = '';
  } catch {
    if (controller.signal.aborted) return;
    fBoard.value = editorBoard;
    boardStatus.textContent = taskText('Не удалось открыть выбранную доску. Черновик сохранён.', 'Could not load the selected board. Your draft is still here.');
  } finally { if (!controller.signal.aborted) markPending(false); }
});

fDepartment?.addEventListener('change', () => {
  renderAssignees();
  fColumn.disabled = Boolean(fDepartment.value);
  $('#f-routed-status').hidden = !fColumn.disabled;
  syncChildAssignees();
});
fAssignee?.addEventListener('change', updateCoAssignees);
fCoAssignees?.addEventListener('change', updateCoAssignees);

let originalDraft;
let pendingConflict;
let createKey;
let resumeSession = false;
const taskConflict = $('#task-conflict');
const taskContents = $('#task-contents');
const createFileInput = taskContents?.querySelector('input[type=file]');
const createDrop = createFileInput?.closest('.attachment-drop');
let createFiles = [];

function updateCreateCounts() {
  const draft = taskContentsDraft();
  for (const [name, count] of Object.entries({file: createFiles.length, link: draft.links.length, subtask: draft.subtasks.length,
    checklist: draft.checklists.length, item: draft.checklists.reduce((total, list) => total + list.items.length, 0)})) {
    $(`[data-${name}-count]`, taskContents).textContent = count;
  }
}

function syncChildAssignees() {
  for (const row of taskContents.querySelectorAll('[data-draft-list="subtask"] > fieldset')) {
    const select = row.querySelector('[name=assignee_id]');
    const value = select.value;
    select.replaceChildren(new Option(T.unassigned, ''), ...[...fAssignee.options].filter(option => option.value && !option.disabled)
      .map(option => option.cloneNode(true)));
    if ([...select.options].some(option => option.value === value)) select.value = value;
    const field = row.querySelector('[data-child-column]');
    field.hidden = Boolean(fDepartment.value);
    const column = field.querySelector('select');
    const selected = column.value;
    column.replaceChildren(new Option(taskText('По умолчанию', 'Default'), ''), ...taskFields.columns.map(item => new Option(item.name, item.id)));
    if ([...column.options].some(option => option.value === selected)) column.value = selected;
  }
}

function selectCreateFiles(files) {
  const status = $('[data-file-status]', taskContents);
  if (createFiles.length + files.length > 10 || files.some(file => !file.size || file.size > 20 * 1024 ** 2)) {
    status.textContent = taskText('Выберите до 10 непустых файлов по 20 МиБ или меньше.', 'Choose up to 10 nonempty files of 20 MiB or less.');
    return;
  }
  status.textContent = '';
  createFiles.push(...files);
  $('[data-create-files]', taskContents).replaceChildren(...createFiles.map((file, index) => {
    const item = document.createElement('li');
    const remove = Object.assign(document.createElement('button'), {className: 'btn-ghost', type: 'button',
      textContent: taskText('Убрать', 'Remove')});
    remove.setAttribute('aria-label', `${remove.textContent}: ${file.name}`);
    remove.dataset.removeFile = index;
    item.append(file.name, ' ', remove);
    return item;
  }));
  updateCreateCounts();
}

createFileInput?.addEventListener('change', () => {
  selectCreateFiles([...createFileInput.files]);
  createFileInput.value = '';
});
createDrop?.addEventListener('dragover', event => {
  if (!event.dataTransfer.types.includes('Files')) return;
  event.preventDefault();
  if (!saveTaskBtn.disabled) createDrop.setAttribute('data-drag', '');
});
createDrop?.addEventListener('dragleave', () => createDrop.removeAttribute('data-drag'));
createDrop?.addEventListener('drop', event => {
  event.preventDefault();
  createDrop.removeAttribute('data-drag');
  if (!saveTaskBtn.disabled) selectCreateFiles([...event.dataTransfer.files]);
});
taskContents?.addEventListener('click', event => {
  const button = event.target.closest('button');
  if (!button || saveTaskBtn.disabled) return;
  if ('removeFile' in button.dataset) {
    createFiles.splice(Number(button.dataset.removeFile), 1);
    selectCreateFiles([]);
    createFileInput.focus();
  } else if ('removeDraft' in button.dataset) {
    const row = button.closest('[data-draft-row]');
    const list = row.parentElement;
    row.remove();
    $(`[data-add-draft="${list.dataset.draftList}"]`, taskContents).focus();
  } else if (button.dataset.addDraft) {
    const kind = button.dataset.addDraft;
    const list = $(`[data-draft-list="${kind}"]`, taskContents);
    if (list.children.length >= 20) return;
    list.append($(`[data-draft-template="${kind}"]`, taskContents).content.cloneNode(true));
    if (kind === 'subtask') syncChildAssignees();
    $('input', list.lastElementChild).focus();
  }
  updateCreateCounts();
});
taskContents?.addEventListener('input', event => {
  if (event.target.matches('[data-links]')) {
    event.target.removeAttribute('aria-invalid');
    $('#task-link-error').textContent = '';
  }
  updateCreateCounts();
});
$('#task-form')?.addEventListener('invalid', event => {
  for (let section = event.target.closest('details'); section; section = section.parentElement.closest('details')) section.open = true;
}, true);

function taskContentsDraft() {
  const lines = field => field.value.split(/\r?\n/).map(line => line.trim()).filter(Boolean);
  return {
    links: lines($('[data-links]', taskContents)),
    checklists: [...$('[data-draft-list="checklist"]', taskContents).children].map(row => ({
      title: $('[name=title]', row).value.trim(), items: lines($('[name=items]', row)),
    })),
    subtasks: [...$('[data-draft-list="subtask"]', taskContents).children].map(row => {
      const assignee = Number($('[name=assignee_id]', row).value);
      const minutes = durationValue(row);
      return {title: $('[name=title]', row).value.trim(), description: $('[name=description]', row).value.trim(),
        column_id: !fDepartment.value && Number($('[name=column_id]', row).value) || null,
        assignee_id: assignee || null, priority: $('[name=priority]', row).value,
        deadline: deadlineValue($('[data-deadline-fields]', row)),
        estimates: assignee ? {people: [{user_id: assignee, planned_minutes: minutes}]} : {general_minutes: minutes},
      };
    }),
  };
}

function taskDraft() {
  return {
    title: fTitle.value, description: fDesc.value, priority: fPriority.value,
    deadline: deadlineValue(fDeadline), planned_start: fPlanned.value || null,
    tag_ids: [...selectedTagIds].sort((a, b) => a - b),
    assignee_id: fAssignee.value ? Number(fAssignee.value) : null,
    co_assignee_ids: [...fCoAssignees.querySelectorAll('input:checked')].map(input => Number(input.value)).sort((a, b) => a - b),
    column_id: fColumn.value ? Number(fColumn.value) : null,
    department: fDepartment.value,
    ...(!fId.value && {board_id: editorBoard}),
    work_kind: fWorkKind.value,
    ...(!fId.value && {estimates: {people: [...fNewPlan.querySelector('[data-estimate-people]').children].filter(field => field.dataset.user)
      .map(field => ({user_id: Number(field.dataset.user), planned_minutes: durationValue(field)})),
    general_minutes: fNewPlan.querySelector('[data-user=""]') ? durationValue(fNewPlan.querySelector('[data-user=""]')) : null}}),
  };
}

function openTaskModal(data = {}) {
  const editing = Boolean(data.id);
  taskFieldsRequest?.abort();
  taskFields = activeTaskFields;
  editorBoard = ACTIVE_BOARD_ID;
  fBoard.value = editorBoard;
  fBoard.removeAttribute('aria-busy');
  $('#f-board-row').hidden = editing;
  boardStatus.textContent = '';
  saveTaskBtn.textContent = editing ? taskText('Сохранить', 'Save') : taskText('Создать задачу', 'Create task');
  modalTitleEl.textContent = editing ? data.title : T.newTask;
  taskModal.toggleAttribute('data-editing', editing);
  for (const action of $$('[data-after-create]', taskModal)) { action.hidden = editing; action.disabled = false; }
  taskError.textContent = '';
  pendingConflict = null;
  taskConflict.hidden = true;
  createKey = editing ? null : crypto.randomUUID();
  saveTaskBtn.disabled = false;
  const copy = $('[data-copy-task]', taskModal);
  copy.hidden = !editing;
  copy.dataset.copyTask = editing ? data.id : '';
  const discussion = $('[data-task-discussion]', taskModal);
  discussion.hidden = !editing;
  if (editing) discussion.href = `/tasks/${data.id}`;
  const history = $('.event-log', taskModal);
  history.open = false;
  history.hidden = !editing;
  history.dataset.events = editing ? `/api/tasks/${data.id}/events` : '';
  fId.value        = data.id        || '';
  taskModal.dataset.version = data.version || '';
  fTitle.value     = data.title     || '';
  fTitle.classList.remove('input-error');
  fDesc.value      = data.description || '';
  $('#f-department-row').hidden = editing;
  $('#f-sender-row').hidden = !data.sender_avatar;
  $('#f-sender').innerHTML = data.sender_avatar ? personHTML(data.sender_name, data.sender_avatar, T.taskFrom, true) : '';
  renderTaskFields(data.column_id);
  fNewPlan.hidden = editing;
  $('[data-estimate-people]', fNewPlan).replaceChildren();
  const effortLink = $('#f-edit-plan');
  effortLink.hidden = !editing;
  if (editing) effortLink.href = `/tasks/${data.id}#effort`;
  fWorkKind.value = data.work_kind || 'task';
  fCoAssignees.open = false;
  renderAssignees(data.assignees);
  fPriority.value  = data.priority  || 'medium';
  deadlineValue(fDeadline, data.deadline || null);
  fPlanned.value = data.planned_start || '';

  // multi-tag: restore selected tags
  selectedTagIds = (data.tag_ids || []).map(Number).filter(Boolean);
  renderSelectedTags();

  taskContents.hidden = editing;
  $('#task-editor-extras').open = false;
  taskContents.querySelectorAll('details').forEach(section => { section.open = false; });
  taskContents.querySelectorAll('[data-draft-list]').forEach(list => list.replaceChildren());
  $('[data-links]', taskContents).value = '';
  $('[data-links]', taskContents).removeAttribute('aria-invalid');
  $('#task-link-error').textContent = '';
  createFiles = [];
  selectCreateFiles([]);
  originalDraft = taskDraft();
  watchForm(taskModal, () => JSON.stringify(editing ? taskDraft() : [taskDraft(), taskContentsDraft(), createFiles.length]));
  if (!taskModal.open) taskModal.showModal();
  $('.modal-bd', taskModal).scrollTop = 0;
  if (!editing) fTitle.focus();
}

function closeTaskModal() {
  if (!canDiscard(taskModal)) return;
  taskFieldsRequest?.abort();
  taskModal.close();
}

$('#modal-close')?.addEventListener('click', closeTaskModal);
$('#modal-cancel')?.addEventListener('click', closeTaskModal);
taskModal?.addEventListener('cancel', e => { e.preventDefault(); closeTaskModal(); });

$('#task-conflict-keep')?.addEventListener('click', () => {
  taskModal.dataset.version = pendingConflict.version;
  pendingConflict = null;
  taskConflict.hidden = true;
  saveTaskBtn.disabled = false;
  taskError.textContent = LANG === 'ru' ? 'Черновик сохранён в форме. Нажмите «Сохранить», чтобы применить правки.' : 'Draft kept. Press Save to apply your changes.';
});
$('#task-conflict-load')?.addEventListener('click', () => {
  if (!window.confirm(discardMessage)) return;
  if (pendingConflict.archived_at || !pendingConflict.can_edit) {
    location.assign(`/tasks/${pendingConflict.id}`);
    formBaselines.delete(taskModal);
    return;
  }
  const task = pendingConflict;
  openTaskModal({...task, tag_ids: task.tags.map(tag => tag.id)});
});

$('#task-form')?.addEventListener('submit', async event => {
  event.preventDefault();
  if (saveTaskBtn.disabled) return;
  taskError.textContent = '';
  const title = fTitle.value.trim();
  if (!title) { fTitle.classList.add('input-error'); fTitle.focus(); return; }
  fTitle.classList.remove('input-error');

  const editing = Boolean(fId.value);
  const afterCreate = !editing && event.submitter?.dataset.afterCreate;
  const {department, ...draft} = taskDraft();
  let body;
  if (editing) {
    body = Object.fromEntries(Object.entries(draft).filter(([key, value]) => JSON.stringify(value) !== JSON.stringify(originalDraft[key])));
    if (!Object.keys(body).length) { formBaselines.delete(taskModal); taskModal.close(); return; }
    body.version = Number(taskModal.dataset.version);
  } else {
    body = {...draft, ...taskContentsDraft(), title, description: draft.description.trim()};
    if (createFiles.length + body.links.length > 10) {
      taskError.textContent = taskText('Можно добавить до 10 файлов и ссылок всего.', 'You can add up to 10 files and links total.');
      return;
    }
    if (department) {
      delete body.column_id;
      const route = taskFields.departments[department];
      const confirm = LANG === 'ru' ? `Направить задачу в «${route.name}»? Карточка появится на рабочей доске отдела, а доступ к остальным задачам не изменится.` :
        `Route the task to ${route.name}? It will appear on that department’s board; other tasks stay private.`;
      if (!window.confirm(confirm)) return;
      if (route.department_id) body.target_department_id = route.department_id;
      else body.department_id = Number(department);
    }
  }

  setFormBusy(taskModal, saveTaskBtn, true);
  const extraActions = $$('[data-after-create]', taskModal);
  for (const action of extraActions) action.disabled = true;
  try {
    if (resumeSession && !await refreshFormSession()) { showReauth(taskError); return; }
    resumeSession = false;
    const multipart = !editing && createFiles.length > 0;
    const payload = multipart ? new FormData() : JSON.stringify(body);
    if (multipart) {
      payload.append('task', JSON.stringify(body));
      for (const file of createFiles) payload.append('files', file);
    }
    const res = await apiFetch(editing ? `/api/tasks/${fId.value}` : '/api/tasks', {
      method: editing ? 'PATCH' : 'POST',
      headers: {...(!multipart && {'Content-Type':'application/json'}), ...(!editing && {'Idempotency-Key': createKey})},
      body: payload,
    });
    if (!res.ok || res.redirected) {
      const error = await res.json().catch(() => ({}));
      if (res.status === 401 || error.error === 'Invalid CSRF token') {
        resumeSession = true;
        showReauth(taskError);
      } else if (res.status === 409 && error.current) {
        pendingConflict = error.current;
        const values = $('#task-conflict-fields');
        const labels = LANG === 'ru' ? {title: 'Название', description: 'Описание', priority: 'Приоритет', deadline: 'Срок',
          tag_ids: 'Метки', assignee_id: 'Исполнитель', co_assignee_ids: 'Соисполнители', column_id: 'Статус', planned_start: 'Плановое начало', work_kind: 'Вид работы'} : {title: 'Title', description: 'Description',
          priority: 'Priority', deadline: 'Due date', tag_ids: 'Tags', assignee_id: 'Assignee', co_assignee_ids: 'Co-assignees', column_id: 'Status', planned_start: 'Planned start', work_kind: 'Work type'};
        const [currentLabel, draftLabel] = LANG === 'ru' ? ['Сейчас', 'Черновик'] : ['Current', 'Draft'];
        const currentValue = key => key === 'tag_ids' ? error.current.tags.map(tag => tag.name).join(', ') :
          key === 'assignee_id' ? ASSIGNEES[error.current.assignee_id] || error.current.assignee_id :
          key === 'co_assignee_ids' ? error.current.assignees.filter(a => a.role === 'co').map(a => a.name).join(', ') :
          key === 'column_id' ? error.current.col_name : error.current[key];
        const draftValue = key => key === 'tag_ids' ? TAGS.filter(tag => draft.tag_ids.includes(tag.id)).map(tag => tag.name).join(', ') :
          key === 'assignee_id' ? ASSIGNEES[draft.assignee_id] || draft.assignee_id :
          key === 'co_assignee_ids' ? draft.co_assignee_ids.map(id => ASSIGNEES[id] ?? `#${id}`).join(', ') :
          key === 'column_id' ? COLUMNS_DATA.find(col => col.id === draft.column_id)?.name : draft[key];
        values.replaceChildren(...Object.keys(body).filter(key => key !== 'version').flatMap(key => {
          const term = Object.assign(document.createElement('dt'), {textContent: labels[key]});
          const value = Object.assign(document.createElement('dd'), {textContent: `${currentLabel}: ${currentValue(key) ?? '—'}\n${draftLabel}: ${draftValue(key) ?? '—'}`});
          return [term, value];
        }));
        $('#task-conflict-keep').hidden = Boolean(error.current.archived_at) || !error.current.can_edit;
        taskConflict.hidden = false;
        taskConflict.scrollIntoView({block: 'nearest'});
        taskError.textContent = LANG === 'ru' ? 'Конфликт версий. Ваши правки не потеряны.' : 'Version conflict. Your draft is still here.';
      } else if (error.code === 'idempotency_conflict') {
        taskError.textContent = LANG === 'ru' ? 'Предыдущая отправка уже создала задачу. Верните первоначальные значения для безопасного повтора или проверьте доску перед новым созданием.' :
          'This request already created a task. Retry with the original values or check the board before creating another task.';
      } else if (!editing && ['Invalid link', 'Use an allowed corporate HTTPS link'].includes(error.error)) {
        const links = $('[data-links]', taskContents);
        const reveal = Object.assign(document.createElement('button'), {type: 'button', className: 'btn-ghost',
          textContent: taskText('К полю ссылки', 'Go to link field')});
        const message = taskText('Укажите HTTPS-ссылку с разрешённого домена.', 'Use an allowed corporate HTTPS link.');
        links.setAttribute('aria-invalid', 'true');
        $('#task-link-error').textContent = message;
        reveal.onclick = () => { links.closest('details').open = true; links.focus(); };
        taskError.replaceChildren(message, reveal);
        setFormBusy(taskModal, saveTaskBtn, false);
        reveal.click();
      } else taskError.textContent = error.error || T.taskSaveError;
      return;
    }
    const task = await res.json();
    formBaselines.delete(taskModal);
    setFormBusy(taskModal, saveTaskBtn, false);
    if (afterCreate) {
      const currentBoard = task.board_id === ACTIVE_BOARD_ID;
      if (currentBoard && !filteredBoard && !boundedBoard && !task.subtask_total) {
        if (!$(`.card[data-id="${task.id}"]`)) prependCard(task);
        updateCounts();
      }
      if (afterCreate === 'open') {
        taskModal.close();
        workspaceChanged = true;
        const trigger = $(`.card[data-id="${task.id}"] .card-title`) || $('#btn-add-task-topbar');
        openWorkspaceTask(new URL(`/tasks/${task.id}`, location.origin), trigger);
      } else {
        openTaskModal();
        showToast(!currentBoard ? T.taskRouted : taskText('Задача создана', 'Task created'), 'success');
      }
      return;
    }
    if (!editing && task.board_id !== ACTIVE_BOARD_ID) {
      if (task.can_open_board) location.href = `/?board_id=${task.board_id}`;
      else {
        taskModal.close();
        showToast(T.taskRouted, 'success');
      }
      return;
    }
    taskModal.close();
    if (filteredBoard || boundedBoard || (!editing && task.subtask_total)) {
      saveWorkspacePosition($(`.card[data-id="${task.id}"] .card-title`));
      location.reload();
      return;
    }
    if (editing) {
      replaceCard(task)?.querySelector('.card-title').focus({preventScroll: true});
    } else {
      if (!$(`.card[data-id="${task.id}"]`)) prependCard(task);
      updateCounts();
    }
    showToast(LANG === 'ru' ? 'Задача сохранена' : 'Task saved', 'success');
  } catch {
    taskError.textContent = T.taskSaveError;
  } finally {
    setFormBusy(taskModal, saveTaskBtn, false);
    saveTaskBtn.disabled = Boolean(pendingConflict);
    for (const action of extraActions) action.disabled = saveTaskBtn.disabled;
  }
});

/* ── Card actions ─────────────────────────────────────────────────────────── */
const filteredBoard = [...new URLSearchParams(location.search)].some(([key, value]) => !['board_id', 'task_id', 'board_action'].includes(key) && value);
const boundedBoard = Boolean($('.cards-list[data-next-task]'));
document.addEventListener('click', async e => {
  const card = e.target.closest('.card');
  if (!card || e.target.closest('a')) return;

  if (e.target.closest('.btn-delete')) {
    const button = e.target.closest('.btn-delete');
    if (card.getAttribute('aria-busy') === 'true' || button.disabled) return;
    const label = LANG === 'ru' ? 'В архив' : 'Archive';
    showConfirm(button, taskText('Архивировать задачу?', 'Archive this task?'),
      taskText('Задачу можно восстановить. Подзадачи останутся без изменений.', 'The task can be restored. Subtasks will not change.'), () => {
      boardMutation(card, button, `/api/tasks/${card.dataset.id}/archive`, {
        method: 'POST', headers: {'Content-Type':'application/json'},
        body: JSON.stringify({version: Number(card.dataset.version)}),
      }, () => {
        if (boundedBoard || filteredBoard) { void syncBoard(); return; }
        if (document.activeElement === document.body || card.contains(document.activeElement)) {
          const next = card.nextElementSibling || card.previousElementSibling;
          (next?.querySelector('.card-title') || $('.column-create', card.closest('.column')) || $('#workspace-content')).focus({preventScroll: true});
        }
        card.remove(); updateCounts(); showToast(label, 'success');
      });
    }, label);
    return;
  }

  if (!e.target.closest('.btn-edit')) {
    if (!e.target.closest('details, button, input, select, textarea, label') && !window.getSelection().toString()) $('.card-title', card).click();
    return;
  }
  if (card.getAttribute('aria-busy') === 'true') return;
  card.setAttribute('aria-busy', 'true');
  let task;
  try {
    const response = await apiFetch(`/api/tasks/${card.dataset.id}`);
    if (!response.ok) throw new Error();
    task = await response.json();
  } catch {
    showToast(T.taskSaveError, 'error');
    return;
  } finally {
    card.setAttribute('aria-busy', 'false');
  }
  if (card.isConnected && !$('dialog[open]') && !task.archived_at && !READONLY && task.can_edit) {
    openTaskModal({...task, tag_ids: task.tags.map(tag => tag.id)});
  }
});

/* ── Build card HTML ───────────────────────────────────────────────────────── */
function columnAgeText(enteredAt, now) {
  const minutes = Math.max(0, Math.floor((now / 1000 - enteredAt) / 60));
  if (minutes < 1) return taskText('< 1 мин', '< 1 min');
  if (minutes < 1440) return minutesText(minutes);
  const hours = Math.floor(minutes % 1440 / 60);
  return `${Math.floor(minutes / 1440)} ${taskText('д', 'd')}${hours ? ` ${hours} ${taskText('ч', 'h')}` : ''}`;
}

function refreshColumnAges() {
  const now = Date.now();
  for (const clock of $$('.card-status-age [data-column-entered]')) {
    const text = columnAgeText(Number(clock.dataset.columnEntered), now);
    if (clock.textContent !== text) clock.textContent = text;
  }
}

refreshColumnAges();
setInterval(refreshColumnAges, 15_000);
window.addEventListener('focus', refreshColumnAges);

function personHTML(name, {color, initials, url}, role, sender = false) {
  return `<span class="card-person${sender ? ' card-sender' : ''}" title="${esc(role)}: ${esc(name)}"><span class="avatar card-avatar" style="--ring:${esc(color)}" aria-hidden="true" data-initials="${esc(initials)}">${url ? `<img src="${esc(url)}" alt="" decoding="async" loading="lazy">` : ''}</span><span class="card-person-name">${sender ? `${esc(role)} ` : `<span class="sr-only">${esc(role)}: </span>`}${esc(name)}</span></span>`;
}

function buildCardHTML(task) {
  const taskTags = (task.tags || []).map(t => {
    if (typeof t === 'object') return t;
    const found = TAGS.find(tg => tg.id === t);
    return found || null;
  }).filter(Boolean);
  const tagIds = taskTags.map(t => t.id);
  const prio     = task.priority || 'medium';
  const prioLabel = T.prio?.[prio] || prio;
  const dl = task.deadline ? task.deadline.replace('T', ' ') : null;
  const dueClass = `due-${esc(task.deadline_status)}`;
  const dlDisplay = dl ? fmtDeadline(dl) : '';
  const [assignee, ...coworkers] = task.assignees;
  const assigneeHTML = person => personHTML(ASSIGNEES[person.user_id] ?? person.name, person.avatar,
    person.role === 'primary' ? T.taskAssignee : taskText('Соисполнитель', 'Co-assignee'));

  const tagsHTML = taskTags.length
    ? `<div class="card-tags-row">${taskTags.slice(0, 4).map(t =>
        `<span class="tag-badge" style="--tc:${esc(t.color)}">${esc(t.name)}</span>`
      ).join('')}${taskTags.length > 4 ? `<span class="tag-badge" title="${esc(taskTags.map(t => t.name).join(', '))}">+${taskTags.length - 4}</span>` : ''}</div>`
    : '';

  return `
    <div class="card" data-id="${task.id}" data-version="${task.version}" data-col-id="${task.column_id}" data-tag-ids="${esc(JSON.stringify(tagIds))}" data-deadline="${esc(dl||'')}" data-assignee-id="${task.assignee_id ?? ''}" draggable="true">
      <div class="card-prio-bar prio-${esc(prio)}"></div>
      <div class="card-inner">
        ${tagsHTML}
        <a class="card-title" href="/tasks/${task.id}" title="${esc(task.title)}">${task.is_subtask ? '↳ ' : ''}${esc(task.title)}</a>
        ${task.description_preview ? `<p class="card-desc">${esc(task.description_preview)}</p>` : ''}
        <div class="card-meta-row">
          ${coworkers.length ? `<details class="card-people"><summary>${assigneeHTML(assignee)}<span class="card-people-count" title="${taskText('Соисполнители', 'Co-assignees')}">+${coworkers.length}<span class="sr-only"> ${taskText('соисполнители', 'co-assignees')}</span></span></summary><ul>${coworkers.map(person => `<li>${assigneeHTML(person)}</li>`).join('')}</ul></details>` : assignee ? assigneeHTML(assignee) : ''}
          ${task.sender_avatar ? personHTML(task.sender_name, task.sender_avatar, T.taskFrom, true) : ''}
          ${dl ? `<span class="card-deadline ${dueClass}">${esc(dlDisplay)} · ${esc(DUE_LABELS[task.deadline_status])}</span>` : ''}
          ${task.rollup_planned_minutes !== null || task.rollup_fact_minutes ? `<a class="card-effort" href="/tasks/${task.id}#effort">${taskText('План', 'Plan')} ${minutesText(task.rollup_planned_minutes)} · ${taskText('факт', 'actual')} ${minutesText(task.rollup_fact_minutes)}${task.estimate_state === 'partial' ? ` · ${taskText('частично', 'partial')}` : ''}</a>` : ''}
          ${task.comment_count ? `<a class="card-comments" href="/tasks/${task.id}#comments">${task.comment_count} ${taskText('комм.', 'comments')}${task.unread_comments ? ` · ${task.unread_comments} ${taskText('новых', 'new')}` : ''}</a>` : ''}
          ${task.attachment_count ? `<a href="/tasks/${task.id}#attachments">${taskText('Вложения', 'Attachments')} ${task.attachment_count}</a>` : ''}
          ${[['checklists', taskText('Чек-листы', 'Checklists'), task.checklist_done, task.checklist_total], ['subtasks', taskText('Подзадачи', 'Subtasks'), task.subtask_done, task.subtask_total]]
            .filter(([, , , total]) => total).map(([section, label, done, total]) => `<a href="/tasks/${task.id}#${section}">${label} ${done}/${total}</a>`).join('')}
        </div>
        <div class="card-footer">
          <a class="card-number" href="/tasks/${task.id}">${esc(task.number)}</a>
          <span class="card-status-age">${taskText('В статусе:', 'In status:')} <span data-column-entered="${task.column_entered_at}">${esc(columnAgeText(task.column_entered_at, Date.now()))}</span></span>
          <span class="prio-badge prio-badge-${esc(prio)}">${esc(prioLabel)}</span>
        </div>
      </div>
      <details class="card-menu"><summary aria-label="${taskText('Действия с задачей', 'Task actions')}">⋯</summary><div class="card-menu-items">
        <button type="button" class="btn-ghost btn-edit">${taskText('Редактировать', 'Edit')}</button>
        <a class="btn-ghost" href="/tasks/${task.id}#status">${taskText('Статус', 'Status')}</a>
        ${[['deadline', 'Срок', 'Deadline'], ['assignee', 'Исполнитель', 'Assignee'], ['priority', 'Приоритет', 'Priority']].map(([key, ru, en]) => `<button type="button" class="btn-ghost" data-task-command="${key}" data-id="${task.id}">${taskText(ru, en)}</button>`).join('')}
        <a class="btn-ghost" href="/tasks/${task.id}#properties">${taskText('Все действия', 'All actions')}</a>
        ${task.can_archive ? `<button type="button" class="btn-ghost btn-delete">${taskText('В архив', 'Archive')}</button>` : ''}
      </div></details>
    </div>`;
}

function prependCard(task) {
  const list = $(`#col-${task.column_id}`);
  if (!list) return;
  list.insertAdjacentHTML('afterbegin', buildCardHTML(task));
  initDrag(list.firstElementChild);
}

function replaceCard(task) {
  const old = $(`.card[data-id="${task.id}"]`);
  if (!old) return;
  const targetList = $(`#col-${task.column_id}`);
  const temp = document.createElement('div');
  temp.innerHTML = buildCardHTML(task);
  const newCard = temp.firstElementChild;
  if (old.dataset.colId !== String(task.column_id) && targetList) {
    old.remove();
    targetList.append(newCard);
  } else {
    old.replaceWith(newCard);
  }
  initDrag(newCard);
  updateCounts();
  return newCard;
}

/* ── Drag & Drop ───────────────────────────────────────────────────────────── */
let draggedCard = null;
let placeholder = null;
let movingCard = false;

function initDrag(card) {
  if (!card || card.dataset.dragging === '1') return;
  card.dataset.dragging = '1';
  card.addEventListener('dragstart', onDragStart);
  card.addEventListener('dragend',   onDragEnd);
}

$$('.card[draggable="true"]').forEach(initDrag);

function onDragStart(e) {
  if (movingCard || filteredBoard) { e.preventDefault(); return; }
  draggedCard = this;
  this.classList.add('dragging');
  e.dataTransfer.effectAllowed = 'move';
  placeholder = document.createElement('div');
  placeholder.className = 'card-placeholder';
}

function onDragEnd() {
  this.classList.remove('dragging');
  placeholder?.remove();
  placeholder  = null;
  draggedCard  = null;
  $$('.cards-list').forEach(l => l.classList.remove('drag-over'));
}

function initCardDrop(list) {
  list.addEventListener('dragover', e => {
    if (!draggedCard || !placeholder) return;
    e.preventDefault();
    list.classList.add('drag-over');
    const after = getDragAfterElement(list, e.clientY);
    after ? list.insertBefore(placeholder, after) : list.appendChild(placeholder);
  });
  list.addEventListener('dragleave', () => list.classList.remove('drag-over'));
  list.addEventListener('drop', async e => {
    if (!draggedCard) return;
    e.preventDefault();
    list.classList.remove('drag-over');
    const card = draggedCard;
    const active = card.contains(document.activeElement) ? document.activeElement : null;
    const originalList = card.parentElement;
    const originalNext = card.nextElementSibling === placeholder ? placeholder.nextElementSibling : card.nextElementSibling;
    const previousColumn = card.dataset.colId;
    const newColId = Number(list.dataset.colId);
    list.insertBefore(card, placeholder?.parentElement === list ? placeholder : null);
    placeholder?.remove();
    card.dataset.colId = newColId;
    movingCard = true;
    try {
      const response = await apiFetch(`/api/tasks/${card.dataset.id}/move`, {
        method: 'POST', headers: {'Content-Type':'application/json'},
        body: JSON.stringify({column_id: newColId, before_id: Number(card.nextElementSibling?.dataset.id ?? list.dataset.nextTask) || null,
          version: Number(card.dataset.version)}),
      });
      if (!response.ok) {
        const error = await response.json().catch(() => ({}));
        throw new Error(error.error || T.taskSaveError);
      }
      const task = await response.json();
      if (boundedBoard) {
        saveWorkspacePosition(card.querySelector('.card-title'));
        location.reload();
      } else {
        const updated = replaceCard(task);
        if (active) updated?.querySelector('.card-title').focus({preventScroll: true});
      }
    } catch (error) {
      originalList.insertBefore(card, originalNext?.parentElement === originalList ? originalNext : null);
      card.dataset.colId = previousColumn;
      active?.focus({preventScroll: true});
      showToast(error.message || T.taskSaveError, 'error');
    } finally {
      movingCard = false;
    }
  });
}

if (!READONLY) $$('.cards-list').forEach(initCardDrop);

function getDragAfterElement(container, y) {
  return $$('.card:not(.dragging)', container).reduce((closest, child) => {
    const box    = child.getBoundingClientRect();
    const offset = y - box.top - box.height / 2;
    return (offset < 0 && offset > closest.offset) ? { offset, element: child } : closest;
  }, { offset: Number.NEGATIVE_INFINITY }).element;
}

/* ── Column order ──────────────────────────────────────────────────────────── */
const columnBoard = $('#board');
const columnScroller = columnBoard.parentElement;
const addColumnPlaceholder = $('#add-column-btn-col');
let columnDrag = null;
let savingColumnOrder = false;

function boardColumns() {
  return $$('.column[data-col-id]', columnBoard);
}

function updateColumnSteps() {
  const columns = boardColumns();
  columns.forEach((column, index) => {
    $('[data-column-step="-1"]', column)?.setAttribute('aria-disabled', String(index === 0));
    $('[data-column-step="1"]', column)?.setAttribute('aria-disabled', String(index === columns.length - 1));
  });
}
updateColumnSteps();

async function saveColumnMove(column, before) {
  if (savingColumnOrder) return;
  const columns = boardColumns();
  const reordered = columns.filter(item => item !== column);
  const index = before ? reordered.indexOf(before) : reordered.length;
  if (index < 0 || columns.indexOf(column) === index) return;
  reordered.splice(index, 0, column);
  const columnIds = reordered.map(item => Number(item.dataset.colId));

  savingColumnOrder = true;
  try {
    const response = await apiFetch(`/api/boards/${ACTIVE_BOARD_ID}/columns/order`, {
      method: 'PUT',
      headers: {'Content-Type':'application/json'},
      body: JSON.stringify({
        previous_column_ids: columns.map(item => Number(item.dataset.colId)),
        column_ids: columnIds,
      }),
    });
    if (!response.ok || response.redirected) {
      showToast(response.status === 409 ? T.columnOrderConflict : T.columnOrderError, 'error');
      return;
    }

    const active = document.activeElement;
    columnBoard.insertBefore(column, before || addColumnPlaceholder);
    updateColumnSteps();
    if (column.contains(active)) active.focus({preventScroll: true});
    column.scrollIntoView({block: 'nearest', inline: 'nearest'});

    const positions = new Map(columnIds.map((id, position) => [id, position]));
    COLUMNS_DATA.sort((a, b) => positions.get(a.id) - positions.get(b.id));
    COLUMNS_DATA.forEach(item => { item.position = positions.get(item.id); });
    const selected = fColumn.value;
    for (const id of columnIds) {
      const option = fColumn.querySelector(`option[value="${id}"]`);
      if (option) fColumn.appendChild(option);
    }
    fColumn.value = selected;
  } catch {
    showToast(T.columnOrderError, 'error');
  } finally {
    savingColumnOrder = false;
  }
}

function markColumnTarget() {
  const {column, x} = columnDrag;
  const target = boardColumns().find(item => {
    if (item === column) return false;
    const box = item.getBoundingClientRect();
    return x < box.left + box.width / 2;
  }) || addColumnPlaceholder;
  if (target === columnDrag.target) return;
  columnDrag.target?.classList.remove('column-drop-before');
  target.classList.add('column-drop-before');
  columnDrag.target = target;
}

function scrollColumnDrag() {
  if (!columnDrag?.active) return;
  const box = columnScroller.getBoundingClientRect();
  const scroll = columnScroller.scrollLeft;
  if (columnDrag.x < box.left + 44) columnScroller.scrollLeft -= 12;
  if (columnDrag.x > box.right - 44) columnScroller.scrollLeft += 12;
  if (columnScroller.scrollLeft !== scroll) markColumnTarget();
  columnDrag.frame = requestAnimationFrame(scrollColumnDrag);
}

columnBoard.addEventListener('pointerdown', e => {
  const handle = e.target.closest('.column-move-handle');
  if (!handle || e.button !== 0 || columnDrag || savingColumnOrder || boardColumns().length < 2) return;
  columnDrag = {pointerId: e.pointerId, column: handle.closest('.column'), startX: e.clientX};
  handle.setPointerCapture(e.pointerId);
});

columnBoard.addEventListener('pointermove', e => {
  if (columnDrag?.pointerId !== e.pointerId) return;
  columnDrag.x = e.clientX;
  if (!columnDrag.active) {
    if (Math.abs(e.clientX - columnDrag.startX) < 6) return;
    columnDrag.active = true;
    columnDrag.column.classList.add('column-moving');
    columnDrag.frame = requestAnimationFrame(scrollColumnDrag);
  }
  markColumnTarget();
});

function finishColumnDrag(e) {
  if (columnDrag?.pointerId !== e.pointerId) return;
  const {column, active, target, frame} = columnDrag;
  columnDrag = null;
  cancelAnimationFrame(frame);
  column.classList.remove('column-moving');
  target?.classList.remove('column-drop-before');
  const box = columnScroller.getBoundingClientRect();
  if (active && e.type === 'pointerup' &&
      e.clientX >= box.left && e.clientX <= box.right &&
      e.clientY >= box.top && e.clientY <= box.bottom) {
    saveColumnMove(column, target === addColumnPlaceholder ? null : target);
  }
}

['pointerup', 'pointercancel', 'lostpointercapture'].forEach(type => {
  columnBoard.addEventListener(type, finishColumnDrag);
});

function stepColumn(column, direction) {
  if (savingColumnOrder || columnDrag) return;
  const columns = boardColumns();
  const index = columns.indexOf(column);
  const next = index + direction;
  if (next < 0 || next >= columns.length) return;
  saveColumnMove(column, direction < 0 ? columns[next] : (columns[next + 1] || null));
}

columnBoard.addEventListener('click', e => {
  const button = e.target.closest('[data-column-step]');
  if (button && button.getAttribute('aria-disabled') !== 'true') stepColumn(button.closest('.column'), Number(button.dataset.columnStep));
});
columnBoard.addEventListener('keydown', e => {
  const handle = e.target.closest('.column-move-handle');
  if (!handle || !['ArrowLeft', 'ArrowRight'].includes(e.key)) return;
  e.preventDefault();
  stepColumn(handle.closest('.column'), e.key === 'ArrowLeft' ? -1 : 1);
});

/* ── Update counts ─────────────────────────────────────────────────────────── */
function updateCounts() {
  $$('.column').forEach(col => {
    const count = $$('.card', col).filter(c => c.style.display !== 'none').length;
    const badge = col.querySelector('.column-count');
    if (badge) badge.textContent = count;
  });
}

/* ── Column rename modal ───────────────────────────────────────────────────── */
const colModal     = $('#col-modal');
const colModalId   = $('#col-modal-id');
const colNameInput = $('#col-name-input');

const closeColModal = bindBoardDialog(colModal, $('#col-modal-close'), $('#col-modal-cancel'));

$('#col-modal-save')?.addEventListener('click', event => {
  const id   = colModalId.value;
  const name = colNameInput.value.trim();
  if (!name) return;
  boardMutation(colModal, event.currentTarget, `/api/boards/${ACTIVE_BOARD_ID}/columns/${id}`, {
    method: 'PATCH', headers: {'Content-Type':'application/json'}, body: JSON.stringify({ name }),
  }, () => {
    const col = $(`#column-${id}`);
    if (col) {
      $('.column-title', col).textContent = name;
      $('.col-rename-btn', col).dataset.name = name;
      fColumn.querySelector(`option[value="${id}"]`).textContent = name;
      COLUMNS_DATA.find(c => c.id === Number(id)).name = name;
    }
    formBaselines.delete(colModal);
    closeColModal();
  });
});

document.addEventListener('click', e => {
  const renBtn = e.target.closest('.col-rename-btn');
  if (!renBtn) return;
  colModalId.value = renBtn.dataset.id;
  colNameInput.value = renBtn.dataset.name;
  watchForm(colModal);
  renBtn.focus({preventScroll: true});
  colModal.showModal();
});

/* ── Column delete ─────────────────────────────────────────────────────────── */
document.addEventListener('click', async e => {
  const delBtn = e.target.closest('.col-delete-btn');
  if (!delBtn) return;
  const id = delBtn.dataset.id;
  showConfirm(delBtn, taskText('Удалить столбец?', 'Delete column?'), T.confirmDelCol, async () => {
    if (savingColumnOrder || columnDrag) return;
    savingColumnOrder = true;
    try {
      const res = await apiFetch(`/api/boards/${ACTIVE_BOARD_ID}/columns/${id}`, { method: 'DELETE' });
      if (!res.ok) { showToast((await res.json()).error, 'error'); return; }
      const col = $(`#column-${id}`);
      if (col) {
        if (col.contains(document.activeElement)) $('#btn-add-column').focus({preventScroll: true});
        col.remove();
        updateColumnSteps();
      }
      fColumn.querySelector(`option[value="${id}"]`)?.remove();
      const idx = COLUMNS_DATA.findIndex(c => c.id === parseInt(id));
      if (idx !== -1) COLUMNS_DATA.splice(idx, 1);
    } catch {
      showToast(T.taskSaveError, 'error');
    } finally {
      savingColumnOrder = false;
    }
  });
});

/* ── Add column ────────────────────────────────────────────────────────────── */
const addColModal      = $('#add-col-modal');
const addColNameInput  = $('#add-col-name-input');

function showAddColumnUI(event) {
  addColNameInput.value = '';
  addColNameInput.classList.remove('input-error');
  watchForm(addColModal);
  event.currentTarget.focus({preventScroll: true});
  addColModal.showModal();
}
const closeAddColModal = bindBoardDialog(addColModal, $('#add-col-modal-close'), $('#add-col-modal-cancel'));

$('#add-col-modal-save')?.addEventListener('click', event => {
  const name = addColNameInput.value.trim();
  if (!name) { addColNameInput.classList.add('input-error'); addColNameInput.focus(); return; }
  addColNameInput.classList.remove('input-error');
  if (savingColumnOrder || columnDrag) return;
  boardMutation(addColModal, event.currentTarget, `/api/boards/${ACTIVE_BOARD_ID}/columns`, {
    method: 'POST', headers: {'Content-Type':'application/json'}, body: JSON.stringify({ name }),
  }, col => {
    COLUMNS_DATA.push(col);
    addColumnPlaceholder.insertAdjacentHTML('beforebegin', buildColumnHTML(col));
    updateColumnSteps();
    initCardDrop($(`#col-${col.id}`));
    fColumn.appendChild(new Option(col.name, col.id));
    formBaselines.delete(addColModal);
    closeAddColModal();
  });
});

function buildColumnHTML(col) {
  const renLabel = LANG === 'ru' ? 'Переименовать' : 'Rename';
  const delLabel = LANG === 'ru' ? 'Удалить столбец' : 'Delete column';
  return `
    <div class="column" data-col-id="${col.id}" id="column-${col.id}">
      <div class="column-header">
        <div class="column-header-left">
          <div class="column-move-controls">${COLUMN_MOVE_HANDLE}${COLUMN_MOVE_BUTTONS}</div>
          <span class="column-title" data-col-id="${col.id}">${esc(col.name)}</span>
          <span class="column-count badge">0</span>
        </div>
        <div class="column-header-right">
          <button class="icon-btn col-rename-btn" data-id="${col.id}" data-name="${esc(col.name)}" title="${renLabel}">
            <svg width="12" height="12" fill="none" viewBox="0 0 24 24"><path stroke="currentColor" stroke-width="2" stroke-linecap="round" d="M11 4H4a2 2 0 00-2 2v14a2 2 0 002 2h14a2 2 0 002-2v-7"/><path stroke="currentColor" stroke-width="2" stroke-linecap="round" d="M18.5 2.5a2.121 2.121 0 013 3L12 15l-4 1 1-4z"/></svg>
          </button>
          <button class="icon-btn col-delete-btn" data-id="${col.id}" title="${delLabel}">
            <svg width="12" height="12" fill="none" viewBox="0 0 24 24"><path stroke="currentColor" stroke-width="2" stroke-linecap="round" d="M3 6h18M8 6V4h8v2M19 6l-1 14H6L5 6"/></svg>
          </button>
        </div>
        ${col.is_done ? '' : `<button type="button" class="icon-btn column-create" data-task-command="create" data-column="${col.id}" aria-label="${taskText('Создать задачу в столбце', 'Create task in column')}" title="${taskText('Создать задачу', 'Create task')}"><svg class="ui-icon" aria-hidden="true"><use href="#ui-plus"/></svg></button>`}
      </div>
      <div class="cards-list" id="col-${col.id}" data-col-id="${col.id}"></div>
    </div>`;
}

$('#btn-add-column')?.addEventListener('click', showAddColumnUI);
$('#btn-add-column-inline')?.addEventListener('click', showAddColumnUI);
$('#btn-add-task-topbar')?.addEventListener('click', () => openTaskModal());
$('[data-create-task]')?.addEventListener('click', () => openTaskModal());

/* ── Column templates ─────────────────────────────────────────────────────── */
const templateModal = $('#column-template-modal');
const boardTemplate = $('#board-template');

if (templateModal) {
  const select = $('#column-template-select');
  const name = $('#column-template-name');
  const names = $('#column-template-names');
  const submit = $('#column-template-submit');

  function renderTemplate() {
    const custom = select.value === 'custom';
    $('#column-template-name-row').hidden = !custom;
    $('#column-template-note').hidden = custom;
    $('#column-template-custom-note').hidden = !custom;
    name.required = custom;
    names.readOnly = !custom;
    names.value = (custom ? COLUMNS_DATA.map(col => col.name) : COLUMN_TEMPLATES[select.value].columns).join('\n');
    submit.textContent = custom ? T.saveTemplate : T.applyTemplate;
  }

  $('#btn-column-templates').addEventListener('click', () => {
    if (!closeAddColModal()) return;
    renderTemplate();
    watchForm(templateModal);
    templateModal.showModal();
  });
  select.addEventListener('change', renderTemplate);
  bindBoardDialog(templateModal, $('#column-template-close'));

  $('#column-template-form').addEventListener('submit', event => {
    event.preventDefault();
    const custom = select.value === 'custom';
    if (submit.disabled || savingColumnOrder || columnDrag) return;
    const body = custom
      ? {name: name.value.trim(), columns: names.value.split('\n').map(col => col.trim()).filter(Boolean)}
      : {template_id: select.value};
    if (!custom && !window.confirm(LANG === 'ru' ? 'Применить шаблон? Названия и порядок столбцов могут измениться. Задачи сохранятся.' :
      'Apply the template? Column names and order may change. Tasks are preserved.')) return;
    boardMutation(templateModal, submit, custom ? '/api/column-templates' : `/api/boards/${ACTIVE_BOARD_ID}/column-template`, {
      method: custom ? 'POST' : 'PUT', headers: {'Content-Type':'application/json'}, body: JSON.stringify(body),
    }, data => {
      if (custom) {
        COLUMN_TEMPLATES[data.id] = data;
        select.add(new Option(data.name, data.id), select.options.length - 1);
        boardTemplate.add(new Option(data.name, data.id));
        select.value = data.id;
        name.value = '';
        renderTemplate();
        watchForm(templateModal);
        $('[data-form-status]', templateModal).textContent = T.templateSaved;
      } else {
        formBaselines.delete(templateModal);
        location.href = `/?board_id=${ACTIVE_BOARD_ID}`;
      }
    });
  });
}

/* ── Board modal ───────────────────────────────────────────────────────────── */
const boardModal      = $('#board-modal');
const boardModalId    = $('#board-modal-id');
const boardNameInput  = $('#board-name-input');
const boardColorVal   = $('#board-color-val');
const boardDeleteRow  = $('#board-delete-row');
const boardModalTitle = $('#board-modal-title');

function selectBoardColor(color) {
  boardColorVal.value = color;
  $$('.color-swatch', boardModal).forEach(swatch => swatch.setAttribute('aria-pressed', String(swatch.dataset.color === color)));
}

function openBoardModal(mode, trigger, data = {}) {
  boardModalTitle.textContent = mode === 'edit'
    ? (LANG === 'ru' ? 'Редактировать доску' : 'Edit board')
    : (LANG === 'ru' ? 'Новая доска' : 'New board');
  boardModalId.value   = data.id    || '';
  boardNameInput.value = data.name  || '';
  selectBoardColor(data.color || $('.color-swatch', boardModal).dataset.color);
  boardTemplate.value = '';
  $('#board-template-row').style.display = mode === 'edit' ? 'none' : '';
  boardDeleteRow.style.display = mode === 'edit' ? 'block' : 'none';
  watchForm(boardModal);
  trigger.focus({preventScroll: true});
  boardModal.showModal();
}
bindBoardDialog(boardModal, $('#board-modal-close'), $('#board-modal-cancel'));

$$('.color-swatch').forEach(btn => {
  btn.addEventListener('click', () => {
    if (boardModal.getAttribute('aria-busy') === 'true') return;
    selectBoardColor(btn.dataset.color);
  });
});

$('#btn-add-board')?.addEventListener('click', event => openBoardModal('new', event.currentTarget));

document.addEventListener('click', e => {
  const editBtn = e.target.closest('.board-nav-edit');
  if (editBtn && !e.ctrlKey && !e.metaKey && !e.shiftKey && !e.altKey) {
    e.preventDefault();
    const details = editBtn.closest('details');
    details.open = false;
    openBoardModal('edit', $('summary', details), {
      id:    editBtn.dataset.id,
      name:  editBtn.dataset.name,
      color: editBtn.dataset.color,
    });
  }
});

$('#board-modal-save')?.addEventListener('click', event => {
  const name  = boardNameInput.value.trim();
  const color = boardColorVal.value;
  if (!name) return;
  const id = boardModalId.value;

  boardMutation(boardModal, event.currentTarget, id ? `/api/boards/${id}` : '/api/boards', {
    method: id ? 'PATCH' : 'POST', headers: {'Content-Type':'application/json'},
    body: JSON.stringify(id ? {name, color} : {name, color, template_id: boardTemplate.value}),
  }, board => {
    formBaselines.delete(boardModal);
    location.href = `/?board_id=${id || board.id}`;
  });
});

$('#board-delete-btn')?.addEventListener('click', event => {
  const button = event.currentTarget;
  if (boardModal.getAttribute('aria-busy') === 'true') return;
  showConfirm(button, taskText('Архивировать доску?', 'Archive board?'), T.confirmDelBoard, () => {
    const id = boardModalId.value;
    boardMutation(boardModal, button, `/api/boards/${id}`, {method: 'DELETE'}, () => {
      formBaselines.delete(boardModal);
      location.href = '/';
    });
  }, taskText('Архивировать', 'Archive'));
});

/* ── Tags ──────────────────────────────────────────────────────────────────── */
$('#tag-add-form')?.addEventListener('submit', e => {
  e.preventDefault();
  const nameInput  = $('#tag-name-input');
  const colorInput = $('#tag-color-input');
  const name = nameInput.value.trim();
  if (!name) return;
  const form = e.currentTarget;
  boardMutation(form, $('button', form), '/api/tags', {
    method: 'POST', headers: {'Content-Type':'application/json'},
    body: JSON.stringify({ name, color: colorInput.value }),
  }, tag => {
    TAGS.push(tag);
    $('#tags-empty')?.remove();
    const row = document.createElement('div');
    row.className = 'tag-pill';
    row.style.setProperty('--tc', tag.color);
    row.dataset.id = tag.id;
    const filterUrl = new URL(location.href);
    filterUrl.searchParams.delete('task_id');
    filterUrl.searchParams.set('tag_id', tag.id);
    const filter = document.createElement('a');
    filter.className = 'tag-filter-link';
    filter.href = filterUrl;
    filter.dataset.filterTag = tag.id;
    filter.innerHTML = `<span class="tag-dot" style="background:${tag.color}"></span>${esc(tag.name)}`;
    const remove = document.createElement('button');
    remove.type = 'button';
    remove.className = 'tag-del-btn';
    remove.dataset.id = tag.id;
    remove.setAttribute('aria-label', `${LANG === 'ru' ? 'Удалить метку' : 'Delete tag'}: ${tag.name}`);
    remove.textContent = '×';
    row.append(filter, remove);
    $('#sidebar-tags-list').appendChild(row);
    const opt = new Option(tag.name, tag.id);
    opt.dataset.color = tag.color;
    fTagSelect?.appendChild(opt);
    nameInput.value = '';
    watchForm(form);
  });
});

$('#sidebar-tags-list')?.addEventListener('click', async e => {
  // Delete tag button
  const btn = e.target.closest('.tag-del-btn');
  if (btn) {
    e.stopPropagation();
    const id = parseInt(btn.dataset.id);
    showConfirm(btn, taskText('Удалить метку?', 'Delete tag?'), taskText('Метка будет снята со всех связанных задач.', 'The tag will be removed from all linked tasks.'), () => {
      boardMutation(btn.closest('.tag-pill'), btn, `/api/tags/${id}`, {method: 'DELETE'}, () => {
        btn.closest('.tag-pill').remove();
        const idx = TAGS.findIndex(t => t.id === id);
        if (idx !== -1) TAGS.splice(idx, 1);
        fTagSelect?.querySelector(`option[value="${id}"]`)?.remove();
        selectedTagIds = selectedTagIds.filter(t => t !== id);
        if (tagPickerSel) renderSelectedTags();
        if (activeFilterTagId === id) setTagFilter(null);
      });
    });
    return;
  }

  const filter = e.target.closest('[data-filter-tag]');
  if (filter && !e.ctrlKey && !e.metaKey && !e.shiftKey && !e.altKey) {
    e.preventDefault();
    setTagFilter(Number(filter.dataset.filterTag) === activeFilterTagId ? null : filter.dataset.filterTag);
  }
});

/* ── Tag filter logic ──────────────────────────────────────────────────────── */
const activeFilterTagId = Number(new URLSearchParams(location.search).get('tag_id'));
function setTagFilter(id) {
  const url = new URL(location.href);
  url.searchParams.delete('task_id');
  if (id === null) url.searchParams.delete('tag_id');
  else url.searchParams.set('tag_id', id);
  location.assign(url);
}
const activeTag = TAGS.find(tag => tag.id === activeFilterTagId);
if (activeTag) {
  $(`#sidebar-tags-list .tag-pill[data-id="${activeTag.id}"]`)?.classList.add('tag-pill-active');
  $('#filter-chip').hidden = false;
  $('#filter-chip-dot').style.background = activeTag.color;
  $('#filter-chip-name').textContent = activeTag.name;
}
$('#filter-chip-clear')?.addEventListener('click', () => setTagFilter(null));

/* ── Enter key in add-col modal ────────────────────────────────────────────── */
addColNameInput?.addEventListener('keydown', e => {
  if (e.key === 'Enter') { e.preventDefault(); $('#add-col-modal-save').click(); }
});

/* ── Share Modal ───────────────────────────────────────────────────────────── */
if (typeof IS_OWNER !== 'undefined' && IS_OWNER && !READONLY) {
  const shareModal     = $('#share-modal');
  const shareButton    = $('#btn-share');
  const membersList    = $('#members-list');
  const departmentLead = $('#department-lead');
  const departmentStaff = $('#department-staff');
  const inviteInput = $('#invite-username');
  const departmentForm = $('#department-form');
  const status = $('[data-form-status]', shareModal);
  const roles = JSON.parse(shareModal.dataset.roles);

  function openShareModal(trigger) {
    if (shareModal.open) return;
    inviteInput.value = '';
    departmentForm.reset();
    if (!shareModal.dataset.reauth) status.textContent = '';
    watchForm(shareModal, () => JSON.stringify([inviteInput.value, departmentLead.value,
      ...$$('input:checked', departmentStaff).map(field => field.value)]));
    trigger.focus({preventScroll: true});
    shareModal.showModal();
    $('.modal-bd', shareModal).scrollTop = 0;
  }
  function closeShareModal() { if (canDiscard(shareModal)) shareModal.close(); }

  shareButton.addEventListener('click', () => openShareModal(shareButton));
  document.addEventListener('click', e => {
    const access = e.target.closest('[data-board-access]');
    if (!access || e.ctrlKey || e.metaKey || e.shiftKey || e.altKey) return;
    e.preventDefault();
    const menu = access.closest('details');
    menu.open = false;
    openShareModal(menu.closest('[inert]') ? $('#sidebar-open') : $('summary', menu));
  });
  $('#share-modal-close').addEventListener('click', closeShareModal);
  $('#share-modal-done').addEventListener('click', closeShareModal);
  shareModal.addEventListener('cancel', e => { e.preventDefault(); closeShareModal(); });
  shareModal.addEventListener('click', e => { if (e.target === shareModal) closeShareModal(); });

  // invite member
  $('#invite-btn')?.addEventListener('click', event => {
    const username = inviteInput.value.trim();
    if (!username || shareModal.getAttribute('aria-busy') === 'true') return;
    if (!window.confirm(LANG === 'ru' ? 'Разрешить сотруднику редактировать задачи на этой доске?' :
      'Allow this employee to edit tasks on this board?')) return;
    const employee = /^#([1-9][0-9]*)$/.exec(username);
    boardMutation(shareModal, event.currentTarget, `/api/boards/${ACTIVE_BOARD_ID}/members`, {
      method: 'POST', headers: {'Content-Type':'application/json'},
      body: JSON.stringify(employee ? {user_id: Number(employee[1])} : {username}),
    }, member => {
      $('#members-empty')?.remove();
      const row = $('#member-row-template').content.firstElementChild.cloneNode(true);
      row.dataset.userId = member.user_id;
      const label = member.username ? `@${member.username}` : `#${member.user_id}`;
      $('.member-name', row).textContent = label;
      $('.member-role', row).textContent = roles[member.role];
      const remove = $('.member-remove-btn', row);
      remove.setAttribute('aria-label', `${remove.textContent}: ${label}`);
      membersList.appendChild(row);
      ASSIGNEES[member.user_id] = label;
      departmentLead.add(new Option(label, member.user_id));
      departmentStaff.insertAdjacentHTML('beforeend', `<label class="department-staff-item"><input type="checkbox" name="staff_ids" value="${member.user_id}"/><span>${esc(label)}</span></label>`);
      inviteInput.value = '';
      inviteInput.focus();
      status.textContent = LANG === 'ru' ? 'Участник добавлен' : 'Member added';
    });
  });

  // remove member
  membersList?.addEventListener('click', e => {
    const btn = e.target.closest('.member-remove-btn');
    if (!btn || shareModal.getAttribute('aria-busy') === 'true') return;
    const row = btn.closest('.member-row');
    const label = $('.member-name', row).textContent;
    const consequence = LANG === 'ru' ? `Отозвать доступ к доске у ${label}? Назначенные задачи останутся доступны сотруднику.` :
      `Revoke board access for ${label}? Tasks assigned to this employee will remain accessible.`;
    if (!window.confirm(consequence + (isDirty(shareModal) ? ` ${discardMessage}` : ''))) return;
    boardMutation(shareModal, btn, `/api/boards/${ACTIVE_BOARD_ID}/members/${row.dataset.userId}`, {method: 'DELETE'}, () => {
      formBaselines.delete(shareModal);
      location.reload();
    });
  });

  departmentForm.addEventListener('submit', event => {
    event.preventDefault();
    if (shareModal.getAttribute('aria-busy') === 'true') return;
    const consequence = LANG === 'ru' ? 'Изменить маршрут? Это повлияет на получателей новых поручений отдела.' :
      'Change the route? This changes who can receive new department tasks.';
    if (!window.confirm(consequence + (inviteInput.value ? ` ${discardMessage}` : ''))) return;
    const form = new FormData(departmentForm);
    boardMutation(shareModal, event.submitter || $('button[type="submit"]', departmentForm), `/api/boards/${ACTIVE_BOARD_ID}/department`, {
      method: 'PUT', headers: {'Content-Type':'application/json'},
      body: JSON.stringify({lead_id: departmentLead.value ? Number(departmentLead.value) : null, staff_ids: form.getAll('staff_ids').map(Number)}),
    }, () => {
      formBaselines.delete(shareModal);
      location.reload();
    });
  });

}

const boardActionUrl = new URL(location.href);
const boardAction = boardActionUrl.searchParams.get('board_action');
if (boardAction) {
  boardActionUrl.searchParams.delete('board_action');
  history.replaceState(history.state, '', boardActionUrl);
  if (boardAction === 'new') openBoardModal('new', $('#btn-add-board') || $('#workspace-content'));
  else if (boardAction === 'edit' && IS_OWNER) $('.board-nav-edit')?.click();
  else if (boardAction === 'access' && IS_OWNER) $('#btn-share')?.click();
  else if (boardAction === 'task' && !READONLY) openTaskModal();
}

const taskPage = document.querySelector('.task-page');
const sectionNav = taskPage.querySelector('.task-section-nav');
const sections = [...taskPage.querySelectorAll('[data-task-view]')];
const discussionView = taskPage.querySelector('[data-task-view=comments]');
const overviewDiscussion = taskPage.querySelector('[data-overview-discussion]');

function notifyTaskWorkspace(type, url) {
  if (window.parent !== window) window.parent.postMessage({taskWorkspace: type, url}, location.origin);
}

function showTaskSection(id, reveal = false) {
  const target = document.getElementById(id);
  const active = id === 'comments' ? 'comments' : target?.closest('[data-task-view]')?.dataset.taskView || 'overview';
  for (const section of sections) section.hidden = section.dataset.taskView !== active;
  const discussion = active === 'comments' ? discussionView : overviewDiscussion;
  if (commentsPanel.parentElement !== discussion) discussion.append(commentsPanel);
  for (const link of sectionNav.querySelectorAll('a')) {
    if (link.hash === `#${active}`) link.setAttribute('aria-current', 'location');
    else link.removeAttribute('aria-current');
  }
  const details = target?.matches('details') ? target : target?.querySelector('details.event-log');
  if (details) details.open = true;
  if (reveal) requestAnimationFrame(() => target?.scrollIntoView({block: 'start', behavior: 'instant'}));
  notifyTaskWorkspace('section', location.href);
}

sectionNav.addEventListener('click', event => {
  const link = event.target.closest('a');
  if (!link || event.ctrlKey || event.metaKey || event.shiftKey || event.altKey) return;
  event.preventDefault();
  history.replaceState(history.state, '', link.hash);
  showTaskSection(link.hash.slice(1));
});
window.addEventListener('hashchange', () => showTaskSection(location.hash.slice(1), true));
showTaskSection(requestedSection, Boolean(requestedSection));

const actionMenu = taskPage.querySelector('.task-action-menu');
document.addEventListener('click', event => {
  if (!actionMenu.contains(event.target)) actionMenu.open = false;
});
actionMenu.addEventListener('keydown', event => {
  if (event.key !== 'Escape' || !actionMenu.open) return;
  event.preventDefault();
  actionMenu.open = false;
  actionMenu.querySelector('summary').focus();
});

if (window.parent !== window) {
  document.addEventListener('keydown', event => {
    if (event.key === 'Escape' && !event.defaultPrevented && !document.querySelector('dialog[open]')) notifyTaskWorkspace('close');
  });
  document.addEventListener('click', event => {
    const link = event.target.closest('a[href]');
    if (!link || event.defaultPrevented || event.button || event.ctrlKey || event.metaKey || event.altKey || event.shiftKey || link.target ||
        link.origin !== location.origin || !/^(?:\/|\/archive|\/tasks\/[1-9]\d*)$/.test(link.pathname) || link.pathname === location.pathname) return;
    event.preventDefault();
    notifyTaskWorkspace('navigate', link.href);
  });
  const restore = taskPage.querySelector('[data-restore-panel]');
  restore?.addEventListener('submit', async event => {
    event.preventDefault();
    const button = restore.querySelector('[type=submit]');
    if (button.disabled) return;
    const status = restore.querySelector('[role=status]');
    const fields = new FormData(restore);
    const column = fields.get('column_id');
    status.textContent = '';
    setFormBusy(restore, button, true);
    try {
      await taskRequest(`${commentPath}/restore`, 'POST', {version: Number(fields.get('version')), ...(column && {column_id: Number(column)})});
      notifyTaskWorkspace('changed');
      notifyTaskWorkspace('close');
    } catch (error) {
      status.textContent = error.message;
    } finally { setFormBusy(restore, button, false); }
  });
}

const inlineAssignees = taskPage.querySelector('[data-inline=assignees]');
let assigned = JSON.parse(taskPage.dataset.assignees), assignmentOptions;

function renderInlineAssignees() {
  const primary = inlineAssignees.elements.assignee_id;
  const coworkers = inlineAssignees.querySelector('[data-coworkers]');
  const selected = primary.value;
  coworkers.closest('fieldset').hidden = !selected;
  inlineAssignees.querySelector('[data-assignee-warning]').hidden = selected !== '' || !assigned.some(person => person.role === 'co');
  for (const input of coworkers.querySelectorAll('input')) {
    input.disabled = input.value === selected;
    input.closest('label').hidden = input.disabled;
  }
}

if (inlineAssignees) {
  const details = inlineAssignees.closest('details');
  const primary = inlineAssignees.elements.assignee_id;
  const button = inlineAssignees.querySelector('[type=submit]');
  const status = inlineAssignees.querySelector('[role=status]');
  details.addEventListener('toggle', async () => {
    if (!details.open || assignmentOptions) return;
    status.textContent = taskText('Загрузка…', 'Loading…');
    try {
      assignmentOptions = (await taskRequest(`${commentPath}/assignment-options`)).people;
      const people = new Map(Object.entries(assignmentOptions));
      for (const person of assigned) if (!people.has(String(person.user_id))) people.set(String(person.user_id), person.name);
      const options = [...people].sort((a, b) => a[1].localeCompare(b[1], document.documentElement.lang));
      primary.replaceChildren(new Option(taskText('Не назначен', 'Unassigned'), ''), ...options.map(([id, name]) => new Option(name, id)));
      primary.value = assigned.find(person => person.role === 'primary')?.user_id ?? '';
      inlineAssignees.querySelector('[data-coworkers]').replaceChildren(...options.map(([id, name]) => {
        const label = document.createElement('label');
        const input = Object.assign(document.createElement('input'), {type: 'checkbox', name: 'co_assignee_ids', value: id,
          checked: assigned.some(person => person.role === 'co' && String(person.user_id) === id)});
        label.append(input, ` ${name}`);
        return label;
      }));
      primary.disabled = button.disabled = false;
      renderInlineAssignees();
      watchForm(inlineAssignees);
      status.textContent = '';
    } catch (error) {
      if (error.status === 401) showReauth(status);
      else status.textContent = error.message;
    }
  });
  primary.addEventListener('change', renderInlineAssignees);
}

for (const form of taskPage.querySelectorAll('[data-inline]')) {
  const field = form.dataset.inline;
  const deadlineFields = form.querySelector('[data-deadline-fields]');
  if (deadlineFields) deadlineValue(deadlineFields, taskPage.dataset.deadline || null);
  if (form !== inlineAssignees) watchForm(form);
  const button = form.querySelector('[type=submit]');
  const status = form.querySelector('[role=status]');
  const autoSave = form.querySelector('[data-save-on-change]');
  autoSave?.addEventListener('change', () => form.requestSubmit(button));
  let reauth = false;
  form.addEventListener('submit', async event => {
    event.preventDefault();
    if (button.disabled || (button.hidden && !autoSave)) return;
    const restoreFocus = document.activeElement === autoSave;
    const value = new FormData(form, button);
    const payload = {version: Math.max(Number(taskPage.dataset.version), Number(form.dataset.version || 0))};
    if (field === 'status') payload.column_id = Number(value.get('column_id'));
    else if (field === 'priority') payload.priority = value.get('priority');
    else if (field === 'deadline') payload.deadline = deadlineValue(deadlineFields);
    else {
      payload.assignee_id = Number(value.get('assignee_id')) || null;
      payload.co_assignee_ids = payload.assignee_id ? value.getAll('co_assignee_ids').map(Number) : [];
    }
    setFormBusy(form, button, true);
    status.textContent = autoSave ? taskText('Сохранение…', 'Saving…') : '';
    status.classList.remove('inline-error');
    let updated;
    try {
      if (reauth && !await refreshFormSession()) { showReauth(status); return; }
      updated = await taskRequest(form.dataset.method ? `${commentPath}/${form.dataset.method}` : commentPath,
        form.dataset.method ? 'POST' : 'PATCH', payload);
      reauth = false;
    } catch (error) {
      reauth = error.status === 401 || error.message === 'Invalid CSRF token';
      if (reauth) showReauth(status);
      else if (error.status === 409 && error.data.current) {
        const current = error.data.current;
        const serverValue = {status: current.col_name, deadline: current.deadline, priority: form.elements.priority?.querySelector(`option[value="${current.priority}"]`)?.textContent,
          assignees: current.assignees.map(person => person.name).join(', ')}[field];
        status.textContent = `${taskText('Карточка изменилась. Сейчас:', 'Task changed. Current value:')} ${serverValue || '—'} `;
        if (String(current.board_id) === taskPage.dataset.currentBoard &&
            (field === 'status' ? current.can_transition : current.can_edit && !current.archived_at)) {
          const accept = Object.assign(document.createElement('button'), {type: 'button', className: 'btn-ghost',
            textContent: current.next_columns ? taskText('Показать актуальный переход', 'Show current transition') :
              taskText('Принять версию, оставить правку', 'Accept version, keep draft')});
          accept.onclick = () => {
            form.dataset.version = current.version;
            if (current.next_columns) renderNextStatus(form, current);
            status.textContent = button.hidden ? taskText('Следующего статуса нет.', 'There is no next status.') :
              taskText('Проверьте правку и сохраните ещё раз.', 'Review your edit and save again.');
            (button.hidden ? sectionNav.querySelector('a') : button).focus();
          };
          status.append(accept);
        }
      } else status.textContent = error.message;
    } finally {
      setFormBusy(form, button, false);
      if (autoSave) {
        button.hidden = Boolean(updated);
        status.classList.toggle('inline-error', !updated);
        if (restoreFocus && document.activeElement === document.body) autoSave.focus({preventScroll: true});
      }
    }
    if (!updated) return;
    const usedCurrentVersion = payload.version === Number(taskPage.dataset.version);
    form.dataset.version = updated.version;
    if (usedCurrentVersion) taskPage.dataset.version = updated.version;
    if (field === 'status' && updated.next_columns) {
      renderNextStatus(form, updated);
    } else if (field !== 'status') {
      const label = taskPage.querySelector(`[data-inline-value="${field}"]`);
      if (field === 'assignees') {
        assigned = updated.assignees;
        label.textContent = assigned.map(person => person.name).join(', ') || taskText('Не назначены', 'Unassigned');
        for (const input of inlineAssignees.querySelectorAll('input[name=co_assignee_ids]')) input.checked = assigned.some(person => person.role === 'co' && String(person.user_id) === input.value);
        renderInlineAssignees();
        quickTimeButton.hidden = !assigned.some(person => person.user_id === taskActor);
      } else if (field === 'deadline') {
        deadlineValue(deadlineFields, updated.deadline);
        label.textContent = deadlineFields.querySelector('[data-due-preview]').textContent;
        label.className = `due-${updated.deadline_status}`;
      } else label.textContent = form.elements.priority.selectedOptions[0].textContent;
    }
    watchForm(form);
    status.textContent = taskText('Сохранено.', 'Saved.');
    notifyTaskWorkspace('changed');
    if (effortPanel.open && ![estimateForm, allocationForm, timeForm].some(isDirty)) await loadEffort();
  });
}

function renderNextStatus(form, task) {
  form.querySelector('[data-current-status]').textContent = task.col_name;
  const button = form.querySelector('[type=submit]');
  const next = task.next_columns[0];
  button.hidden = !next;
  if (next) {
    button.value = next.id;
    button.textContent = `${taskText('Далее:', 'Next:')} ${next.name}`;
  }
}

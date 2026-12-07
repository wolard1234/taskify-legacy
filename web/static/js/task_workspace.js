const workspace = document.querySelector('#task-workspace');
const workspaceLoading = workspace.querySelector('[data-workspace-loading]');
const workspaceTitle = workspace.querySelector('strong');
const workspaceExpand = workspace.querySelector('[data-workspace-expand]');
const workspaceLink = workspace.querySelector('[data-workspace-link]');
const workspaceRetry = workspace.querySelector('[data-workspace-retry]');
const workspaceRefresh = document.querySelector('[data-workspace-refresh]');
const workspaceSearchInput = document.querySelector('#workspace-search-input');
const narrowWorkspace = matchMedia('(max-width: 840px)');
const workspaceEnglish = document.documentElement.lang === 'en';
const workspaceSource = [...document.querySelectorAll('.work-area, #sidebar')];
const loadingLabel = workspaceLoading.textContent;
const workspaceScrollPanels = () => [...document.querySelectorAll('.board-scroll, .cards-list')];
const workspaceDetails = () => [...document.querySelectorAll('main details')];
let workspaceFrame, workspaceTrigger, workspacePosition, workspaceAnchor, workspaceTask, workspaceChanged = false, workspaceClosing = false;

function workspaceScroll(position) {
  if (!position) return {window: [scrollX, scrollY], panels: workspaceScrollPanels().map(node => [node.scrollLeft, node.scrollTop])};
  window.scrollTo({left: position.window[0], top: position.window[1], behavior: 'instant'});
  workspaceScrollPanels().forEach((node, i) => {
    if (position.panels[i]) node.scrollTo({left: position.panels[i][0], top: position.panels[i][1], behavior: 'instant'});
  });
}

function saveWorkspacePosition(active = document.activeElement) {
  active ||= document.activeElement;
  if (active === workspaceRefresh) active = workspaceTrigger;
  const focus = active?.matches('a[href]') ? {href: active.getAttribute('href'), cardTitle: active.matches('.card-title')} : null;
  history.replaceState({...history.state, workspaceRestore: {position: workspaceScroll(), open: workspaceDetails().map(item => item.open), focus}}, '');
}

if (history.state?.workspaceRestore) {
  const {workspaceRestore, ...state} = history.state;
  history.replaceState(state, '');
  workspaceDetails().forEach((item, i) => { if (i < workspaceRestore.open.length) item.open = workspaceRestore.open[i]; });
  window.addEventListener('load', () => requestAnimationFrame(() => {
    workspaceScroll(workspaceRestore.position);
    if (workspaceRestore.focus) {
      const {href, cardTitle} = workspaceRestore.focus;
      const link = [...document.links].find(link => link.getAttribute('href') === href && link.matches('.card-title') === cardTitle);
      (link || document.querySelector('.workspace-views a[aria-current], .sidebar-link[aria-current]') || workspaceSearchInput)?.focus({preventScroll: true});
    }
  }), {once: true});
}

function workspaceLayout() {
  const expanded = !workspace.hidden && (narrowWorkspace.matches || workspaceExpand.getAttribute('aria-pressed') === 'true');
  document.body.classList.toggle('workspace-open', !workspace.hidden);
  document.body.classList.toggle('workspace-full', expanded);
  for (const node of workspaceSource) {
    node.inert = expanded || (node.id === 'sidebar' ? node.classList.contains('collapsed') : matchMedia('(max-width: 900px)').matches && !document.querySelector('#sidebar').classList.contains('collapsed'));
  }
  if (!workspace.hidden && !expanded && workspaceAnchor !== undefined) {
    window.scrollBy({top: workspaceTrigger.getBoundingClientRect().top - workspaceAnchor, behavior: 'instant'});
  }
}

function workspaceTaskUrl(value) {
  const url = new URL(value, location.href);
  return url.origin === location.origin && /^\/tasks\/[1-9]\d{0,18}$/.test(url.pathname) ? url : null;
}

function showWorkspace(url, trigger) {
  workspaceTask = workspaceLink.href = url.href;
  const embedded = new URL(workspaceTask);
  embedded.searchParams.set('panel', '1');
  workspaceLoading.textContent = loadingLabel;
  workspaceLoading.hidden = false;
  workspaceRetry.hidden = true;
  if (workspace.hidden) {
    workspacePosition = workspaceScroll();
    workspaceTrigger = trigger || [...document.links].find(link => link.href === url.href && link.matches('.card-title')) || [...document.links].find(link => link.href === url.href);
    workspaceAnchor = workspaceTrigger?.closest('main') ? workspaceTrigger.getBoundingClientRect().top : undefined;
    if (workspaceTrigger !== workspaceSearchInput) workspaceTrigger?.setAttribute('aria-expanded', 'true');
    workspace.hidden = false;
    workspaceLayout();
    workspaceFrame = Object.assign(document.createElement('iframe'), {title: workspaceTitle.textContent, src: embedded.href});
    workspaceFrame.addEventListener('load', () => {
      workspaceRetry.hidden = workspaceLoading.hidden = Boolean(workspaceFrame.contentDocument?.querySelector('.task-page'));
      workspaceFrame.hidden = !workspaceLoading.hidden;
      if (!workspaceLoading.hidden) {
        workspaceLoading.textContent = workspaceEnglish ? 'Task unavailable. If your session expired, sign in in a new tab and retry here.' :
          'Карточка недоступна. Если сессия истекла, войдите в новой вкладке и повторите загрузку здесь.';
      }
    });
    workspace.append(workspaceFrame);
  } else {
    if (trigger && trigger !== workspaceTrigger) {
      if (workspaceTrigger !== workspaceSearchInput) workspaceTrigger?.removeAttribute('aria-expanded');
      workspaceTrigger = trigger;
      workspaceAnchor = trigger.closest('main') ? trigger.getBoundingClientRect().top : undefined;
      if (trigger !== workspaceSearchInput) trigger.setAttribute('aria-expanded', 'true');
    }
    const current = workspaceFrame.contentDocument?.querySelector('.task-page') && new URL(workspaceFrame.contentDocument.URL);
    if (current && current.pathname === embedded.pathname && current.search === embedded.search) workspaceLoading.hidden = true;
    else workspaceFrame.hidden = true;
    workspaceFrame.contentWindow.location.replace(embedded.href);
  }
  workspaceTitle.focus({preventScroll: true});
}

function workspaceDirty() {
  return workspaceFrame?.contentDocument && workspaceFrame.contentWindow.hasDirtyForms?.();
}

function canLeaveWorkspace() {
  if (workspaceFrame?.contentDocument?.querySelector('[aria-busy="true"][data-mutation]')) return false;
  return !workspaceDirty() || window.confirm(workspaceEnglish ? 'Discard unsaved changes?' : 'Отбросить несохранённые изменения?');
}

function closeWorkspace() {
  if (workspace.hidden || workspaceClosing || !canLeaveWorkspace()) return;
  workspaceClosing = true;
  history.back();
}

workspace.querySelector('[data-workspace-close]').onclick = closeWorkspace;
workspaceRetry.onclick = () => showWorkspace(new URL(workspaceTask));
workspaceExpand.onclick = () => {
  workspaceExpand.setAttribute('aria-pressed', String(workspaceExpand.getAttribute('aria-pressed') !== 'true'));
  workspaceLayout();
};
narrowWorkspace.addEventListener('change', workspaceLayout);
workspaceRefresh.onclick = () => { saveWorkspacePosition(); location.reload(); };

document.addEventListener('click', event => {
  const link = event.target.closest('a[href]');
  if (!link || event.defaultPrevented || event.button || event.ctrlKey || event.metaKey || event.shiftKey || event.altKey || link.target || link.closest('#task-workspace')) return;
  const url = workspaceTaskUrl(link.href);
  if (!url) return;
  event.preventDefault();
  if (!canLeaveWorkspace()) return;
  const editor = link.closest('#task-modal');
  if (editor) {
    if (!canDiscard(editor)) return;
    editor.close();
  }
  const returnTo = editor ? document.querySelector(`.card[data-id="${url.pathname.split('/').pop()}"] .card-title`) :
    link.closest('#workspace-search') ? workspaceSearchInput : link;
  openWorkspaceTask(url, returnTo);
});

function openWorkspaceTask(url, trigger) {
  history[workspace.hidden ? 'pushState' : 'replaceState']({...history.state, workspaceTask: url.href}, '');
  showWorkspace(url, trigger);
}

document.addEventListener('keydown', event => { if (event.key === 'Escape' && !event.defaultPrevented && !document.querySelector('dialog[open]')) closeWorkspace(); });
window.addEventListener('beforeunload', event => {
  if (workspaceDirty()) { event.preventDefault(); event.returnValue = ''; }
});
window.addEventListener('popstate', () => {
  const url = history.state?.workspaceTask;
  if (url) { showWorkspace(workspaceTaskUrl(url)); return; }
  if (workspace.hidden) return;
  if (!workspaceClosing && !canLeaveWorkspace()) {
    history.pushState({...history.state, workspaceTask}, '');
    return;
  }
  workspaceClosing = false;
  workspace.hidden = true;
  workspaceExpand.setAttribute('aria-pressed', 'false');
  workspaceFrame.remove();
  workspaceFrame = null;
  workspaceLayout();
  workspaceScroll(workspacePosition);
  if (workspaceTrigger !== workspaceSearchInput) workspaceTrigger?.removeAttribute('aria-expanded');
  workspaceTrigger?.focus({preventScroll: true});
  workspaceRefresh.hidden = !workspaceChanged;
  if (workspaceChanged && typeof syncBoard === 'function') void syncBoard();
});

window.addEventListener('message', event => {
  if (event.origin !== location.origin || !workspaceFrame || event.source !== workspaceFrame.contentWindow) return;
  const {taskWorkspace, url} = event.data || {};
  if (taskWorkspace === 'changed') workspaceChanged = true;
  else if (taskWorkspace === 'close') closeWorkspace();
  else if (taskWorkspace === 'section' && typeof url === 'string') {
    const target = workspaceTaskUrl(url);
    if (!target || target.pathname !== new URL(workspaceTask).pathname) return;
    target.searchParams.delete('panel');
    workspaceTask = workspaceLink.href = target.href;
    history.replaceState({...history.state, workspaceTask}, '');
  } else if (taskWorkspace === 'navigate' && typeof url === 'string' && canLeaveWorkspace()) {
    const target = new URL(url, location.href);
    if (target.origin !== location.origin) return;
    if (workspaceTaskUrl(target)) openWorkspaceTask(target);
    else location.assign(target.href);
  }
});

const workspaceLocation = new URL(location.href);
const workspaceLinkedTask = workspaceLocation.pathname === '/' && workspaceLocation.searchParams.get('task_id');
if (workspaceLinkedTask && /^[1-9]\d{0,18}$/.test(workspaceLinkedTask)) {
  workspaceLocation.searchParams.delete('task_id');
  history.replaceState(history.state, '', workspaceLocation);
  const taskUrl = workspaceTaskUrl(`/tasks/${workspaceLinkedTask}`);
  openWorkspaceTask(taskUrl, document.querySelector(`.card[data-id="${workspaceLinkedTask}"] .card-title`));
} else if (history.state?.workspaceTask) showWorkspace(workspaceTaskUrl(history.state.workspaceTask));

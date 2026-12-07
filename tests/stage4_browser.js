// Run against the synthetic pilot only. Metadata includes single-use login challenges.
import {mkdtemp} from 'node:fs/promises';
import {dirname, join} from 'node:path';

const [metadata, screenshots] = Bun.argv.slice(2);
const {task, child: fixtureChild, lead, employee, boards, departments, start, end, login, hidden} = await Bun.file(metadata).json();
const stage5 = Bun.env.STAGE5 === '1';
const realScan = stage5 && Bun.env.PILOT_MOCK_SCAN !== '1';
const stage = stage5 ? 5 : 4;
const origin = `http://localhost:${Bun.env.PILOT_PORT || `1558${stage}`}`;
const container = Bun.env.PILOT_CONTAINER || `ccko-stage${stage}-web`;
const profile = await mkdtemp(join(dirname(metadata), `stage${stage}-chrome-`));
const chrome = Bun.spawn(['/Applications/Google Chrome.app/Contents/MacOS/Google Chrome', '--headless=new', '--disable-gpu',
  '--disable-background-networking', '--no-first-run', '--remote-debugging-port=0', `--user-data-dir=${profile}`,
  '--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE localhost', 'about:blank'], {stdout: 'ignore', stderr: 'ignore'});
pilot: try {
  let tab;
  for (let attempt = 0; attempt < 100 && !tab && chrome.exitCode === null; attempt++) {
    try {
      const port = Number((await Bun.file(join(profile, 'DevToolsActivePort')).text()).split('\n')[0]);
      tab = (await (await fetch(`http://127.0.0.1:${port}/json/list`)).json()).find(t => t.type === 'page');
    } catch {}
    if (!tab) await Bun.sleep(80);
  }
  if (!tab) throw Error('Chrome DevTools unavailable');
  const ws = new WebSocket(tab.webSocketDebuggerUrl);
  await new Promise((resolve, reject) => { ws.onopen = resolve; ws.onerror = reject; });
  let id = 0;
  const pending = new Map(), errors = [];
  const call = (method, params = {}) => new Promise((resolve, reject) => {
    pending.set(++id, [resolve, reject]);
    ws.send(JSON.stringify({id, method, params}));
  });
  ws.onmessage = ({data}) => {
    const msg = JSON.parse(data);
    if (msg.id) {
      const [resolve, reject] = pending.get(msg.id);
      pending.delete(msg.id);
      msg.error ? reject(Error(msg.error.message)) : resolve(msg.result);
    } else if (msg.method === 'Runtime.exceptionThrown') errors.push(msg.params.exceptionDetails.exception?.description || msg.params.exceptionDetails.text);
    else if (msg.method === 'Page.javascriptDialogOpening') void call('Page.handleJavaScriptDialog', {accept: msg.params.type !== 'beforeunload'});
  };
  const js = async expression => {
    const r = await call('Runtime.evaluate', {expression, awaitPromise: true, returnByValue: true, userGesture: true});
    if (r.exceptionDetails) throw Error(r.exceptionDetails.exception?.description);
    return r.result.value;
  };
  const wait = async (label, check) => {
    for (let i = 0; i < 100; i++) {
      if (await js(check).catch(() => false)) return;
      await Bun.sleep(75);
    }
    throw Error(`${label}: ${JSON.stringify(await js(`({url:location.pathname, viewport:[innerWidth,document.documentElement.scrollWidth], status:[...document.querySelectorAll('[role=status], [role=alert]')].map(x=>x.textContent).filter(Boolean), head:document.body.innerText.slice(0,350)})`))}\n${errors.join('\n')}`);
  };
  const el = s => `document.querySelector(${JSON.stringify(s)})`;
  const open = async (path, selector) => {
    await call('Page.navigate', {url: origin + path});
    await wait(path, `document.readyState==='complete' && location.pathname===${JSON.stringify(path.split(/[?#]/)[0])} && ${el(selector)}`);
  };
  const click = s => js(`${el(s)}.click()`);
  const set = (s, value) => js(`{const e=${el(s)};e.value=${JSON.stringify(String(value))};e.dispatchEvent(new Event('input',{bubbles:true}));e.dispatchEvent(new Event('change',{bubbles:true}));}`);
  const shot = async (name, selector) => {
    if (selector) await js(`${el(selector)}.scrollIntoView({block:'start',inline:'nearest'})`);
    const {data} = await call('Page.captureScreenshot', {format: 'png'});
    await Bun.write(join(screenshots, `stage${stage}-${name}.png`), Buffer.from(data, 'base64'));
  };
  const scanNext = () => {
    const python = Bun.env.PILOT_PYTHON;
    if (python && (!Bun.env.TASKIFY_DB_PATH || !Bun.env.ATTACHMENTS_PATH || realScan)) throw Error('Native mock scan requires an isolated database and attachments directory');
    const scan = Bun.spawnSync([...(python ? [python] : ['docker', 'exec', container, 'python']), '-c', realScan ?
      'from services.scanning import scan_attachments; assert scan_attachments()' :
      'from unittest.mock import patch; from services.scanning import scan_attachments; p=patch("services.scanning.scan_blob",return_value="ready"); p.start(); assert scan_attachments()']);
    if (scan.exitCode) throw Error(scan.stderr.toString());
  };
  const signIn = async name => {
    await open(`/login#challenge=${login[name]}`, '#redeem-form');
    await wait('POST confirmation visible', `!${el('#redeem-form')}.hidden`);
    await click('#redeem-form button');
    await wait('return to task', `document.readyState==='complete' && location.pathname==='/tasks/${task}' && ${el('#effort')}`);
  };
  const width = (w, mobile) => call('Emulation.setDeviceMetricsOverride', {width: w, height: 920, deviceScaleFactor: 1, mobile});
  const submit = s => js(`${el(s)}.requestSubmit()`);
  const logout = () => js(`(async()=>{const {csrf}=await (await fetch('/api/session')).json(); return (await fetch('/logout',{method:'POST',body:new URLSearchParams({csrf})})).ok;})()`);
  const board = boards['ОПИ'], dept = departments['ОПИ'];
  const period = `from=${start}&to=${end}&department_id=${dept}`;
  const taskUrl = `/tasks/${task}`;
  const fit = 'innerWidth===360 && document.documentElement.scrollWidth===360';
  const title = `Браузерная оценка ${Date.now()}`;
  const operation = '#task-operation';
  const compose = async mobile => {
    const mode = mobile ? 'mobile' : 'desktop';
    const label = `Составная задача · ${mode} · ${Date.now()}`;
    const modal = '#task-modal', form = '#task-form', contents = '#task-contents';
    const checklist = '[data-draft-list="checklist"]';
    const child = '[data-draft-list="subtask"]';
    await click('#btn-add-task-topbar');
    await wait('full editor', `${el(modal)}.open && !${el(contents)}.hidden`);
    await set('#f-title', label);
    await set('#f-department', dept);
    await set('#f-assignee', lead);
    await click('#f-co-assignees summary');
    await click(`#f-co-assignees input[value="${employee}"]`);
    await click('#task-editor-extras summary');
    await set('#f-new-plan [data-hours]', 1);
    await set(`#f-new-plan [data-user="${employee}"] [data-hours]`, 0);
    for (const index of [1, 2, 3]) await click(`${contents} details:nth-child(${index}) summary`);
    const pick = `${contents} input[type=file]`;
    const drop = `${contents} .attachment-drop`;
    await js(`{const data=new DataTransfer();for(const name of ['first.txt','second.txt'])data.items.add(new File([${JSON.stringify('synthetic\n')}],name,{type:'text/plain'}));${mobile ?
      `const input=${el(pick)};input.files=data.files;input.dispatchEvent(new Event('change',{bubbles:true}));` :
      `${el(drop)}.dispatchEvent(new DragEvent('drop',{bubbles:true,cancelable:true,dataTransfer:data}));`}}`);
    await wait('both files selected', `${el('[data-create-files]')}.children.length===2`);
    await set(`${contents} [data-links]`, 'http://example.com/not-allowed');
    await click('[data-add-draft="checklist"]');
    await set(`${checklist} [name=title]`, 'Проверка при создании');
    await set(`${checklist} [name=items]`, 'Первый шаг\nВторой шаг');
    await click('[data-add-draft="subtask"]');
    await set(`${child} [name=title]`, 'Дочерняя задача при создании');
    await set(`${child} [name=assignee_id]`, employee);
    await set(`${child} [name=priority]`, 'high');
    await click(`${child} [data-due-preset="1"]`);
    await set(`${child} [data-minutes]`, 25);
    await wait('composition counters', `${el('[data-file-count]')}.textContent==='2' && ${el('[data-link-count]')}.textContent==='1' && ${el('[data-subtask-count]')}.textContent==='1' && ${el('[data-item-count]')}.textContent==='2'`);
    await submit(form);
    await wait('invalid link focuses the field and preserves one draft', `${el(modal)}.open && ${el('#task-link-error')}.textContent && document.activeElement===${el('[data-links]')} && ${el('[data-create-files]')}.children.length===2 && ${el(`${child} [name=title]`)}.value`);
    await set(`${contents} [data-links]`, 'https://example.com/pilot');
    if (mobile) await wait('editor fits at 360px', `${fit} && ${el(modal)}.scrollWidth<=${el(modal)}.clientWidth+1`);
    await shot(`compose-${mode}`, `${contents} details:first-child`);
    await shot(`compose-${mode}-subtask`, child);
    await submit(form);
    await wait('task saved once with content', `!${el(modal)}.open && [...document.querySelectorAll('.card-title')].some(c=>c.textContent.trim()===${JSON.stringify(label)})`);
    const id = await js(`[...document.querySelectorAll('.card-title')].find(c=>c.textContent.trim()===${JSON.stringify(label)}).closest('.card').dataset.id`);
    await open(`/tasks/${id}`, '#attachments');
    await click('.task-section-nav a[href="#attachments"]');
    await wait('quarantine and corporate link', `document.querySelectorAll('#attachments .attachment-list li').length===3 && !${el('#attachments a[href$="/download"]')} && ${el('#attachments a[href="https://example.com/pilot"]')}`);
    scanNext();
    scanNext();
    await click('#attachments [data-refresh]');
    await wait('two scans completed', `document.querySelectorAll('#attachments a[href$="/download"]').length===2`);
    await click('.task-section-nav a[href="#overview"]');
    await click('#checklists summary');
    await click('#subtasks summary');
    await wait('checklist and child visible', `${el('#checklists summary')}.textContent.includes('0/2') && ${el('#subtasks li a')}.textContent==='Дочерняя задача при создании'`);
    await shot(`composed-${mode}`, '#subtasks');
  };
  await call('Page.enable');
  await call('Runtime.enable');
  await width(1280, false);
  if (stage5 && Bun.env.PILOT_ROLES_ONLY === '1') {
    await open('/login?check=preview', '#redeem-form');
    await width(360, true);
    await wait('login fits', fit);
    await shot('login-mobile');
    for (const [role, path, selector, name] of [
      ['employee', '/my-tasks', '.task-table', 'mine-mobile'],
      ['lead', `/workload?${period}`, '.report-kpis', 'lead-workload-mobile'],
      ['director', '/analytics', '.report-kpis', 'director-analytics-desktop'],
      ['admin', '/admin', 'main', 'admin-desktop'],
    ]) {
      await width(role === 'employee' || role === 'lead' ? 360 : 1280, role === 'employee' || role === 'lead');
      await signIn(role);
      await open(path, selector);
      const statuses = await js(`Promise.all(['/api/tasks/${hidden}', '/api/admin/registrations'].map(p=>fetch(p).then(r=>r.status)))`);
      if (statuses.join() !== (role === 'admin' ? '200,200' : '404,403')) throw Error(`Unexpected ${role} scope: ${statuses}`);
      const searchResults = await js(`Promise.all([fetch('/api/workspace/search?q=CKKO-${hidden}').then(r=>r.json()).then(data=>data.tasks.length),fetch('/api/workspace/search?q=Закрытая').then(r=>r.json()).then(data=>data.boards.length)])`);
      if (searchResults.join() !== (role === 'admin' ? '1,1' : '0,0')) throw Error(`Unexpected ${role} search scope: ${searchResults}`);
      if (role === 'lead') await wait('lead team workload', `${fit} && document.body.innerText.includes('56 ч')`);
      if (role === 'director') await wait('director sees four departments', `['ОПИ','ОИКО','ОМ','ОА'].every(d=>Array.from(document.querySelectorAll('option')).some(o=>o.textContent===d))`);
      await shot(name);
      if (role === 'admin') {
        for (const [path, name] of [['/assigned-by-me', 'assigned-desktop'], ['/my-tasks', 'mine-desktop'], ['/archive', 'archive-desktop'], ['/notifications', 'notifications-desktop']]) {
          await open(path, 'main');
          await shot(name);
        }
        await js(`fetch('/set-lang/en').then(r=>r.ok)`);
        for (const [path, selector, name, marker] of [
          [`/?board_id=${board}`, '#board', 'board', 'Search board'], [taskUrl, '.task-page', 'task', 'Duplicate'],
          ['/tasks', '.task-list-page', 'tasks', 'More filters and sorting'], ['/analytics', '.report-kpis', 'analytics', 'Plan vs. actual'],
           ['/workload', '.report-kpis', 'workload', 'Employee workload'], [`/work-calendars/${lead}`, '.calendar-days', 'calendar', 'Work calendar'],
          ['/archive', 'main', 'archive', 'Archive'], ['/admin', 'main', 'admin', 'Employees and access'],
          ['/notifications', 'main', 'notifications', 'Telegram notifications'],
        ]) {
          await open(path, selector);
          const observed = await js(`document.body.textContent.includes(${JSON.stringify(marker)})`);
          console.log(`EN audit ${name}: ${observed ? marker : 'expected label absent'}`);
          if (name === 'board' || name === 'task' || name === 'analytics') await shot(`en-${name}-desktop`);
        }
      }
      if (!await logout()) throw Error(`${role} logout failed`);
    }
    if (errors.length) throw Error(errors.join('\n'));
    ws.close();
    console.log('Chrome: employee, lead, director, admin; private task/admin ACL; workload and reports; navigation.');
    break pilot;
  }
  await signIn('admin');
  await open(`/analytics?${period}`, '.report-bars');
  await wait('weighted capacity', `document.body.innerText.includes('77.8%') && document.body.innerText.includes('56 ч')`);
  await shot('analytics-desktop');
  const reportLink = `#report-tasks a[href="${taskUrl}#effort"]`;
  const frame = `${el('#task-workspace iframe')}?.contentDocument`;
  const reportContext = await js('location.href');
  await wait('report links retain period and department', `${el('.sidebar-link[href^="/workload?"]')}.href.includes('department_id=${dept}') && ${el('.sidebar-link[href^="/workload?"]')}.href.includes('from=${start}')`);
  await click(reportLink);
  await wait('task beside analytics', `${frame}?.querySelector('#effort').open && !document.body.classList.contains('workspace-full')`);
  await shot('analytics-panel-desktop');
  await click('[data-workspace-expand]');
  await wait('expanded task', `document.body.classList.contains('workspace-full')`);
  await click('[data-workspace-close]');
  await wait('close restores report filters and focus', `${el('#task-workspace')}.hidden && location.href===${JSON.stringify(reportContext)} && document.activeElement===${el(reportLink)}`);
  await open(`/workload?${period}&user_id=${lead}`, '.report-bars');
  await wait('individual drill down', `document.body.innerText.includes('112.5%') && document.body.innerText.includes('−4 ч')`);
  await shot('workload-desktop');
  await open(`/?board_id=${board}`, '.card-effort');
  await wait('board hours', `${el(`.card[data-id="${task}"] .card-effort`)}.textContent.includes('62 ч')`);
  await shot('board-desktop');
  await wait('board appears once with active ancestors', `document.querySelectorAll('.nav-board a.board-nav-item[data-id="${board}"]').length===1 && ${el('.nav-board a[aria-current=page]')}.getBoundingClientRect().width>0`);
  await click('#sidebar-collapse');
  await wait('compact sidebar', `${el('#sidebar')}.classList.contains('compact') && !${el('#sidebar')}.inert`);
  await open(`/?board_id=${board}&q=CKKO-${task}&sort=deadline`, '.card-title');
  await wait('compact mode survives navigation', `${el('#sidebar')}.classList.contains('compact')`);
  await click('#sidebar-open');
  await click('.workspace-views a[href^="/tasks"]');
  await wait('list preserves board and URL filters', `document.readyState==='complete' && location.pathname==='/tasks' && location.search.includes('q=CKKO-${task}') && location.search.includes('sort=deadline') && ${el('.task-table a[href="'+taskUrl+'"]')}`);
  await shot('list-desktop');
  await call('Input.dispatchKeyEvent', {type:'keyDown', key:'k', code:'KeyK', modifiers:2});
  await wait('Ctrl+K focuses header search without navigation', `document.activeElement===${el('#workspace-search-input')} && !document.querySelector('dialog[open]')`);
  await set('#workspace-search-input', `ckko-${task}`);
  await wait('global search returns visible task number', `${el('[data-search-group=tasks] a')}.href.endsWith('${taskUrl}')`);
  await shot('search-desktop');
  await click('[data-search-group=tasks] a');
  await wait('search opens one shell-free task frame', `${frame}?.querySelectorAll('.task-section-nav a').length===6 && !${frame}.querySelector('#sidebar') && ${el('.search-popover')}.hidden && location.pathname==='/tasks'`);
  await wait('explicit direct link in new tab', `${el('[data-workspace-link]')}.href.endsWith('${taskUrl}') && ${el('[data-workspace-link]')}.target==='_blank'`);
  await js(`${frame}.querySelector('.task-section-nav a[href="#comments"]').click()`);
  await wait('discussion is opened and direct link follows section', `${frame}.querySelector('#comments').open && ${el('[data-workspace-link]')}.hash==='#comments'`);
  await shot('task-panel-desktop');
  await js(`${frame}.querySelector('.task-section-nav a[href="#overview"]').click()`);
  await wait('overview reuses discussion form', `${frame}.querySelectorAll('[data-comment-form]').length===1 && ${frame}.querySelector('#overview [data-comment-form]')`);
  await click('[data-workspace-close]');
  await wait('search panel restores result context', `${el('#task-workspace')}.hidden && document.activeElement===${el('#workspace-search-input')} && location.search.includes('sort=deadline')`);
  const missingLink = '.task-table a[data-test-missing]';
  await js(`{const link=${el('.task-table a[href="'+taskUrl+'"]')}; link.dataset.testMissing=''; link.href='/tasks/9223372036854775807'; link.focus(); link.click();}`);
  await wait('unavailable card keeps source and offers retry', `!${el('[data-workspace-retry]')}.hidden && ${el('#task-workspace iframe')}.hidden && location.search.includes('sort=deadline')`);
  await click('[data-workspace-retry]');
  await wait('retry returns to error state', `!${el('[data-workspace-retry]')}.hidden && ${el('#task-workspace iframe')}.hidden`);
  await click('[data-workspace-close]');
  await wait('unavailable card restores focus and query', `${el('#task-workspace')}.hidden && document.activeElement===${el(missingLink)} && location.search.includes('sort=deadline')`);
  await click('.workspace-views a[href^="/?"]');
  await wait('kanban restores filters from list', `document.readyState==='complete' && location.pathname==='/' && location.search.includes('q=CKKO-${task}') && ${el('.card-title')}`);
  await open(`/?board_id=${board}`, '.card-title');
  await click('#btn-add-task-topbar');
  await set('#f-title', `Создать и открыть · ${title}`);
  await click('[data-after-create=open]');
  await wait('create and open leaves editor and displays saved task', `${frame}?.querySelector('h1')?.textContent===${JSON.stringify(`Создать и открыть · ${title}`)} && !${el('#task-modal')}.open`);
  await click('[data-workspace-close]');
  await wait('panel closes and created card remains unique', `document.readyState==='complete' && ${el('#task-workspace')}.hidden && [...document.querySelectorAll('.card-title')].filter(a=>a.textContent===${JSON.stringify(`Создать и открыть · ${title}`)}).length===1`);
  await click('#btn-add-task-topbar');
  await wait('next editor opens', `${el('#task-modal')}.open && document.activeElement===${el('#f-title')}`);
  await set('#f-title', `Создать ещё одну · ${title}`);
  await click('[data-after-create=another]');
  await wait('create another starts a blank draft', `${el('#task-modal')}.open && ${el('#f-title')}.value==='' && [...document.querySelectorAll('.card-title')].filter(a=>a.textContent===${JSON.stringify(`Создать ещё одну · ${title}`)}).length===1`);
  await click('#modal-cancel');
  const childCard = `.card[data-id="${fixtureChild}"]`;
  const initialOrder = await js(`[...${el(childCard)}.parentElement.children].map(c=>c.dataset.id)`);
  const versionBeforeDrag = await js(`${el(childCard)}.dataset.version`);
  const dragChild = stale => js(`{
    const card=${el(childCard)}, list=card.parentElement, transfer=new DataTransfer();
    card.dataset.version=${stale ? Number(versionBeforeDrag) + 1 : JSON.stringify(versionBeforeDrag)};
    card.dispatchEvent(new DragEvent('dragstart', {bubbles:true,dataTransfer:transfer}));
    list.dispatchEvent(new DragEvent('dragover', {bubbles:true,dataTransfer:transfer,clientY:-1}));
    list.dispatchEvent(new DragEvent('drop', {bubbles:true,dataTransfer:transfer}));
    card.dispatchEvent(new DragEvent('dragend', {bubbles:true,dataTransfer:transfer}));
  }`);
  await dragChild(true);
  await wait('failed drag rolls back order', `!movingCard && JSON.stringify([...${el(childCard)}.parentElement.children].map(c=>c.dataset.id))===${JSON.stringify(JSON.stringify(initialOrder))}`);
  await dragChild(false);
  await wait('successful drag saves order', `!movingCard && ${el(childCard)}.parentElement.firstElementChild===${el(childCard)} && ${el(childCard)}.dataset.version!==${JSON.stringify(versionBeforeDrag)}`);
  await open(`/?board_id=${board}`, childCard);
  await wait('saved card order survives reload', `${el(childCard)}.parentElement.firstElementChild===${el(childCard)}`);
  await click('[data-task-command=create]');
  await wait('quick create estimate', `${el(operation)}.open && !${el(operation+' [data-command=estimate]')}.hidden`);
  await set(`${operation} [name=title]`, `Быстро · ${title}`);
  await set(`${operation} [data-command=estimate] [data-hours]`, 0);
  await shot('quick-desktop', operation);
  await submit(`${operation} form`);
  await wait('quick create preserves zero', `!${el(operation)}.open && [...document.querySelectorAll('.card')].some(c=>c.innerText.includes(${JSON.stringify(`Быстро · ${title}`)}) && c.innerText.includes('План 0 мин'))`);
  await click('#btn-add-task-topbar');
  await wait('new task estimate', `${el('#task-modal')}.open && ${el('#f-new-plan [data-hours]')}`);
  await set('#f-title', title);
  await set('#f-desc', '**Сверка формы**');
  await set('#f-department', dept);
  await set('#f-assignee', lead);
  await wait('department assignee selected', `${el('#f-assignee')}.value==='${lead}'`);
  await click('#f-co-assignees summary');
  await click(`#f-co-assignees input[value="${employee}"]`);
  await click('#task-editor-extras summary');
  await set('#f-work-kind', 'meeting');
  await set('#f-new-plan [data-hours]', 2);
  await set('#f-new-plan [data-minutes]', 15);
  await set(`#f-new-plan [data-user="${employee}"] [data-hours]`, 0);
  await shot('create-desktop', '#f-new-plan');
  await submit('#task-form');
  await wait('created directly with estimate', `!${el('#task-modal')}.open && [...document.querySelectorAll('.card')].some(c=>c.innerText.includes(${JSON.stringify(title)}) && c.innerText.includes('2 ч 15 мин'))`);
  const created = await js(`[...document.querySelectorAll('.card-title')].find(c=>c.textContent.trim()===${JSON.stringify(title)}).closest('.card').dataset.id`);
  await click(`.card[data-id="${created}"] .btn-edit`);
  await wait('edit same card with co-assignee', `${el('#task-modal')}.open && ${el(`#f-co-assignees input[value="${employee}"]`)}.checked`);
  await set('#f-desc', '**Исправлено в редакторе**');
  await submit('#task-form');
  await wait('edited task submitted', `!${el('#task-modal')}.open`);
  await open(`/tasks/${created}#effort`, '[data-estimates]');
  await wait('loaded writable effort', `!${el('[data-estimates]')}.hidden && ${el('[data-allocation] select')}.options.length===3 && ${el('.task-page-description strong')}.textContent==='Исправлено в редакторе'`);
  await set('[data-estimates] [data-hours]', 3);
  await submit('[data-estimates]');
  await wait('edited estimate', `${el('[data-effort-summary]')}.textContent.includes('3 ч')`);
  await set('[data-allocation] select', lead);
  await set('[data-allocation] [name=work_date]', start);
  await set('[data-allocation] [data-hours]', 1);
  await submit('[data-allocation]');
  await wait('allocated minutes', `${el('[data-allocations]')}.textContent.includes(${JSON.stringify(start)}) && ${el('[data-allocations]')}.textContent.includes('1 ч')`);
  await shot('effort-desktop', '#effort');
  await click('.task-action-menu > summary');
  await click('[data-task-command=duplicate]');
  await wait('copy dialog ready', `${el(operation)}.open && !${el(operation+' [type=submit]')}.disabled`);
  await set(`${operation} [name=board]`, board);
  await wait('copy options', `${el(operation)}.open && ${el(operation+' [name=column]')}.options.length>1`);
  await click(`${operation} [name=plan]`);
  await click(`${operation} [type=submit]`);
  await wait('copy preview plan, no actuals', `${el(operation+' [data-operation-preview]')}.textContent.includes('План: 3 ч')`);
  await shot('copy-desktop', operation);
  await click(`${operation} [type=submit]`);
  await wait('copy completed', `location.pathname.startsWith('/tasks/') && location.pathname!=='/tasks/${created}' && ${el('[data-effort-summary]')}.textContent.includes('3 ч')`);
  await open(`/tasks/${created}`, '#subtasks');
  await click('#subtasks summary');
  await wait('subtask creator', `!${el('#subtasks [data-create-subtask]')}.hidden`);
  await click('#subtasks [data-create-subtask] summary');
  const childForm = '#subtasks [data-create-subtask] form';
  await set(`${childForm} [name=title]`, 'Сквозная подзадача');
  await set(`${childForm} [data-minutes]`, 30);
  await shot('subtask-desktop', childForm);
  await submit(childForm);
  await wait('child visible in parent list', `${el('#subtasks li a')}.textContent==='Сквозная подзадача'`);
  await click('#checklists summary');
  await wait('checklist buttons', `!${el('#checklists [data-manage]')}.hidden`);
  await click('#checklists [data-manage]');
  await click('#checklists [data-new-checklist]');
  await set('#checklists [name=text]', 'Проверка сценария');
  await submit('#checklists form');
  await wait('checklist saved', `${el('#checklists h3')}.textContent.includes('Проверка сценария')`);
  await js(`[...${el('#checklists')}.querySelectorAll('button')].find(button=>button.textContent==='Добавить пункт').click()`);
  await set('#checklists [name=text]', 'Проверить файл');
  await submit('#checklists form');
  await wait('checklist item appears', `${el('#checklists li input[type=checkbox]')}`);
  await click('#checklists li input[type=checkbox]');
  await wait('checklist completion persists', `${el('#checklists summary')}.textContent.includes('1/1')`);
  await click('.task-section-nav a[href="#attachments"]');
  const fileText = 'synthetic file\n';
  await js(`{const data=new DataTransfer();data.items.add(new File([${JSON.stringify(fileText)}],'synthetic.txt',{type:'text/plain'}));const input=${el('#attachments input[type=file]')};input.files=data.files;input.dispatchEvent(new Event('change',{bubbles:true}));}`);
  await click('#attachments [data-upload]');
  await wait('file in quarantine', `${el('#attachments .attachment-list li')}.textContent.includes('В карантине') && !${el('#attachments .attachment-list a')}`);
  scanNext();
  await click('#attachments [data-refresh]');
  await wait('approved file downloadable', `${el('#attachments .attachment-list a[href$="/download"]')}`);
  if (await js(`fetch(${el('#attachments .attachment-list a[href$="/download"]')}.href).then(r=>r.text())`) !== fileText) throw Error('Downloaded bytes differ');
  await click('#attachments [data-picker] summary');
  await set('#attachments [data-attachment-links]', 'https://example.com/pilot');
  await click('#attachments [data-add-links]');
  await wait('allowed HTTPS link rendered', `${el('#attachments .attachment-list a[href="https://example.com/pilot"]')}`);
  await shot('attachments-desktop', '#attachments');
  if (stage5) {
    await open(`/?board_id=${board}`, '#btn-add-task-topbar');
    await compose(false);
  }
  await width(360, true);
  if (stage5) {
    await open(`/?board_id=${board}`, '#btn-add-task-topbar');
    await wait('kanban fits at 360 px', fit);
    await shot('board-mobile');
    await click('#sidebar-open');
    await wait('mobile sidebar opens', `!${el('#sidebar')}.inert && document.activeElement===${el('#sidebar-collapse')}`);
    await shot('sidebar-mobile');
    await click('#sidebar-collapse');
    await compose(true);
  }
  await open(`/work-calendars/${lead}?${period}`, '.calendar-days');
  await wait('calendar mobile fits', fit);
  await click('#exception summary');
  await set('#exception [name=day]', end);
  await set('#exception [name=kind]', 'adjustment');
  await set('#exception [data-hours]', 2);
  await shot('calendar-mobile', '#exception');
  await submit('#exception form');
  await wait('calendar exception saved', `document.body.innerText.includes('${end} · Изменённый график · 2 ч') && ${fit}`);
  await open(`/tasks?estimate_state=partial`, '.task-table');
  await wait('partial estimate filter at 360 px', `${fit} && ${el('.task-table')}.textContent.includes('Частичная оценка')`);
  await shot('filter-mobile', '.task-table');
  await open('/tasks?estimate_state=missing', '.task-table');
  await wait('missing excludes partial and zero estimates', `${fit} && ${el('.task-table')}.textContent.includes('Без оценки') && !${el('.task-table')}.textContent.includes('Частичная оценка') && !${el('.task-table')}.textContent.includes(${JSON.stringify(`Быстро · ${title}`)})`);
  await open(`/analytics?${period}`, '.report-kpis');
  await wait('analytics mobile fits', fit);
  await shot('analytics-mobile', '.report-kpis');
  if (!await logout()) throw Error('Admin logout failed');
  await signIn('employee');
  await click('[data-quick-time]');
  await wait('own log form', `!${el('[data-log]')}.hidden && document.activeElement===${el('[data-log] [data-hours]')} && ${fit}`);
  await wait('read-only staff plans and actuals', `!${el('[data-effort-people]')}.hidden && ${el('[data-effort-people]')}.textContent.includes('Олег Власов · План: 20 ч · факт: 4 ч')`);
  await set('[data-log] [data-minutes]', 35);
  await set('[data-log] [name=note]', title);
  await shot('log-mobile', '[data-log]');
  await js(`(async()=>{const e=await taskRequest('${taskUrl.replace('/tasks', '/api/tasks')}/time-entries','POST',{version:effortData.version,work_date:${el('[data-log] input[name=work_date]')}.value,duration_minutes:1},crypto.randomUUID()); await taskRequest('/api/time-entries/'+e.entry.id,'DELETE',{version:e.entry.version});})()`);
  await submit('[data-log]');
  await wait('real 409 preserves draft', `${el('[data-effort-status]')}.textContent.includes('Черновик сохранён') && ${el('[data-log] [data-minutes]')}.value==='35' && ${el('[data-log] [name=note]')}.value===${JSON.stringify(title)}`);
  await click('#effort [data-refresh]');
  await wait('rebased form preserves draft', `${el('[data-effort-status]')}.textContent==='' && ${el('[data-log] [name=note]')}.value===${JSON.stringify(title)}`);
  await submit('[data-log]');
  await wait('fact recorded', `${el('[data-entries]')}.textContent.includes('35 мин') && ${el('[data-entries]')}.textContent.includes(${JSON.stringify(title)})`);
  await click('[data-entries] li:first-child button:first-of-type');
  await set('[data-log] [data-minutes]', 45);
  await submit('[data-log]');
  await wait('corrected fact', `${el('[data-entries]')}.textContent.includes('45 мин')`);
  await click('[data-entries] li:first-child button:last-of-type');
  await wait('removed fact', `!${el('[data-entries]')}.textContent.includes(${JSON.stringify(title)})`);
  await click('.task-section-nav a[href="#history"]');
  await wait('human-readable time history', `${el('.event-log ol')}.textContent.includes('Изменение факта времени') && ${el('.event-log ol')}.textContent.includes('45 мин')`);
  if (stage5) {
    const filteredBoard = `/?board_id=${board}&q=CKKO-${fixtureChild}&sort=deadline`;
    const childLink = `.card[data-id="${fixtureChild}"] .card-title`;
    const inPanel = s => `${frame}?.querySelector(${JSON.stringify(s)})`;
    await open(filteredBoard, childLink);
    const oldColumn = await js(`${el(childLink)}.closest('.card').dataset.colId`);
    await click(childLink);
    await wait('mobile card under existing assignee rights', `${frame}?.readyState==='complete' && document.body.classList.contains('workspace-full') && ${inPanel('[data-inline=status][data-method=advance] button')} && !${inPanel('[data-inline=priority]')}`);
    await wait('all six sections fit in mobile panel', `${inPanel('.task-section-nav')}.scrollWidth===${inPanel('.task-section-nav')}.clientWidth`);
    await shot('task-panel-mobile');
    await js(`${inPanel('[data-inline=status] button')}.click()`);
    await wait('assignee moved one step', `${inPanel('[data-inline=status] [role=status]')}?.textContent==='Сохранено.'`);
    await js(`${inPanel('a[href$="?section=subtasks"]')}.click()`);
    await wait('parent restored in same panel', `${inPanel('#subtasks li a')}?.getAttribute('href')==='/tasks/${fixtureChild}'`);
    await click('[data-workspace-close]');
    await wait('nested card returns to filtered board', `document.readyState==='complete' && !${el('#task-workspace iframe')} && location.pathname+location.search===${JSON.stringify(filteredBoard)} && document.activeElement===${el(childLink)}`);
    await wait('kanban refreshes after status change', `${el(childLink)}?.closest('.card').dataset.colId!==${JSON.stringify(oldColumn)} && document.activeElement===${el(childLink)}`);
    await open(`${taskUrl}#effort`, '#effort');
    await wait('time form before revoked session', `!${el('[data-log]')}.hidden`);
  }
  await set('[data-log] [data-minutes]', 25);
  await set('[data-log] [name=note]', 'Черновик после выхода');
  if (!await logout()) throw Error('Employee logout failed');
  await submit('[data-log]');
  await wait('real 401 preserves draft', `${el('[data-effort-status] a[href="/login"]')} && ${el('[data-log] [data-minutes]')}.value==='25' && ${el('[data-log] [name=note]')}.value==='Черновик после выхода'`);
  await shot('log-reauth-mobile', '#effort');
  if (errors.length) throw Error(errors.join('\n'));
  ws.close();
  console.log(`Chrome: login; benchmark; quick create zero; create/edit/co-assignee/allocate/copy; subtask, checklist, quarantine/${realScan ? 'real ClamAV' : 'mock scan'}; ${stage5 ? 'composed creation via synthetic drop/picker with draft retry; ' : ''}HTTPS link; calendar/filters; time add/edit/delete/history, real 401/409 and preserved draft; desktop and 360 px.`);
} finally { chrome.kill(); }

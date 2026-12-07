import assert from 'node:assert/strict';
import {join, resolve} from 'node:path';

const [mode, output, playwrightPath] = Bun.argv.slice(2);
assert(['before', 'after', 'check', 'avatars'].includes(mode));
const {chromium} = await import(resolve(playwrightPath));
const port = mode === 'avatars' ? 15610 : mode === 'before' ? 15603 : 15604;
const origin = `http://localhost:${port}`;
const container = mode === 'avatars' ? `ccko-avatars-regression-${port}` : `ccko-ux-pass-${mode === 'before' ? 'before' : 'after'}-${port}`;
const fixture = await Bun.file('tests/stage4_fixture.py').text();
const loginFixture = () => {
  const proc = Bun.spawnSync(['docker', 'exec', '-i', container, 'python', '-', 'login', '/data/ux.json'], {stdin: Buffer.from(fixture)});
  assert.equal(proc.exitCode, 0, proc.stderr.toString());
  return JSON.parse(proc.stdout.toString());
};
const {task, child, admin, lead, employee, start, end, hidden, boards, login} = loginFixture();
const widths = [1440, 360, 1920, 1280, 1024, 768, 430, 390];
const board = boards['ОПИ'];
const boardPath = `/?board_id=${board}`;
const taskPath = `/tasks/${task}`;
const focusedBoard = `${boardPath}&q=CKKO-${task}`;
const range = `from=${start}&to=${end}`;
const browser = await chromium.launch({channel: 'chrome', args: ['--disable-background-networking']});
const context = await browser.newContext({viewport: {width: 1440, height: 900}, hasTouch: mode === 'avatars'});
await context.route('**/*', route => route.request().url().startsWith(origin) ? route.continue() : route.abort());
const page = await context.newPage();
page.setDefaultTimeout(4500);
const errors = [], metrics = [];
page.on('pageerror', error => errors.push(error.stack || error.message));
page.on('response', response => { if (response.status() >= 500) errors.push(`${response.status()} ${new URL(response.url()).pathname}`); });
let dismissConfirmation = false;
page.on('dialog', dialog => dismissConfirmation ? dialog.dismiss() : dialog.accept());
let nav = 0;
const go = async path => {
  const url = new URL(path, origin);
  if (url.pathname === taskPath) url.searchParams.set('audit', String(++nav));
  const res = await page.goto(url.href);
  assert.equal(res.status(), 200, path);
};
const signIn = async challenge => {
  await go(`/login?pilot=ux#challenge=${challenge}`);
  await page.locator('#redeem-form button').click();
  await page.waitForURL(`**${taskPath}`);
};
let csrf;
const api = async (path, method = 'GET', data, key, multipart) => {
  const response = await page.request.fetch(origin + path, {method, data, multipart, headers: {'X-CSRF-Token': csrf, ...(key && {'Idempotency-Key': key})}});
  assert(response.ok(), `${method} ${path}: ${response.status()} ${await response.text()}`);
  return response.json();
};
const openDetails = async selector => {
  const details = page.locator(selector);
  if (!await details.getAttribute('open') && !(await details.evaluate(el => el.open))) await details.locator(':scope > summary').click();
};
const showPanel = async () => {
  await page.locator(`.card[data-id="${task}"] .card-title`).click();
  await page.frameLocator('#task-workspace iframe:not([hidden])').locator('.task-page h1').waitFor();
};

try {
  if (mode === 'avatars') {
    await signIn(login.admin);
    csrf = (await api('/api/session')).csrf;
    const card = page.locator(`.card[data-id="${task}"]`);
    const cardAvatar = card.locator('.card-avatar').first();
    const boardAvatar = cardAvatar.locator('img');
    const profileButton = page.locator('[data-toggle-profile]');
    const profileSummary = page.locator('#profile-menu > summary');
    const profileLink = page.getByRole('link', {name: 'Фото профиля', exact: true});
    const photoInput = page.locator('#profile-photo');
    const savePhoto = page.getByRole('button', {name: 'Сохранить фото'});
    const resetPhoto = page.getByRole('button', {name: 'Вернуть фото Telegram'});
    const preview = page.locator('.profile-preview img');
    const ownUrl = `${origin}/api/avatars/${admin}`;
    const avatarPattern = '**/api/avatars/*';
    await go('/profile');
    if (await resetPhoto.isVisible()) {
      await resetPhoto.click();
      await page.locator('.photo-current p').getByText('Фото из Telegram').waitFor();
    }
    const original = await (await page.request.get(ownUrl)).body();
    await photoInput.setInputFiles(join(output, 'portraits', '02.jpg'));
    await savePhoto.click();
    await page.locator('.photo-notice').getByText('Фото профиля обновлено.').waitFor();
    const uploaded = await (await page.request.get(ownUrl)).body();
    assert.notDeepEqual(uploaded, original);
    for (const width of widths) {
      await page.setViewportSize({width, height: 900});
      await go(boardPath);
      await boardAvatar.evaluate(image => image.decode());
      assert.equal(await boardAvatar.getAttribute('src'), `/api/avatars/${lead}`);
      const box = await cardAvatar.boundingBox();
      assert.equal(box.width, box.height);
      await page.screenshot({path: join(output, mode, `board-photo-${width}.png`), animations: 'disabled'});
      await page.route(avatarPattern, route => route.fulfill({status: 404}));
      await go(boardPath);
      await boardAvatar.waitFor({state: 'hidden'});
      assert.equal(await boardAvatar.getAttribute('hidden'), '');
      const fallbackBox = await cardAvatar.boundingBox();
      assert.deepEqual([fallbackBox.width, fallbackBox.height], [box.width, box.height]);
      await page.screenshot({path: join(output, mode, `board-initials-${width}.png`), animations: 'disabled'});
      await page.unroute(avatarPattern);
      await go(boardPath);
      if (width <= 900) await profileButton.tap();
      else await profileButton.press('Enter');
      await page.locator('#profile-menu > summary:focus').waitFor();
      await page.locator('[data-toggle-profile][aria-expanded=true]').waitFor({state: 'attached'});
      await page.keyboard.press('Tab');
      assert(await profileLink.evaluate(el => el.matches(':focus-visible')));
      if (width <= 900) {
        for (const control of [profileButton, profileSummary, profileLink, card.locator('.card-people > summary')]) {
          const {width: w, height: h} = await control.boundingBox();
          assert(w >= 44 && h >= 44, `${width}: touch target ${w}×${h}`);
        }
      }
      await page.keyboard.press('Escape');
      assert(await profileSummary.evaluate(el => el === document.activeElement));
      await profileSummary.press('Enter');
      await page.keyboard.press('Tab');
      await page.keyboard.press('Enter');
      await page.waitForURL('**/profile');
      await preview.evaluate(image => image.decode());
      assert.equal(await page.evaluate(() => document.documentElement.scrollWidth), width);
      for (const control of [photoInput, savePhoto, resetPhoto]) {
        const {x, width: w, height: h} = await control.boundingBox();
        assert(h >= 44 && x >= 0 && x + w <= width, `${width}: profile control ${x}, ${w}×${h}`);
      }
      await photoInput.focus();
      await page.keyboard.press('Tab');
      assert(await savePhoto.evaluate(el => el.matches(':focus-visible')));
      await page.screenshot({path: join(output, mode, `profile-${width}.png`), animations: 'disabled'});
    }
    await photoInput.setInputFiles({name: 'bad.jpg', mimeType: 'image/jpeg', buffer: Buffer.from('not a photo')});
    await savePhoto.click();
    await page.locator('#photo-error').getByText(/Не удалось открыть фото/).waitFor();
    assert.deepEqual(await (await page.request.get(ownUrl)).body(), uploaded);
    await resetPhoto.click();
    await page.locator('.photo-current p').getByText('Фото из Telegram').waitFor();
    assert.deepEqual(await (await page.request.get(ownUrl)).body(), original);
    await go(boardPath);
    await page.evaluate(dto => replaceCard(dto), await api(`/api/tasks/${task}`));
    await card.locator('.card-people > summary').click();
    const coAvatar = card.locator('.card-avatar img').nth(1);
    await coAvatar.evaluate(image => image.decode());
    assert.equal(await coAvatar.getAttribute('src'), `/api/avatars/${employee}`);
    assert.notEqual(await cardAvatar.evaluate(el => getComputedStyle(el).borderTopColor), await coAvatar.evaluate(el => getComputedStyle(el.parentElement).borderTopColor));
    assert.deepEqual(errors, []);
    console.log(`Playwright: фото/инициалы, профиль, клавиатура и touch; ${widths.length} ширин; загрузка, удаление и динамическая карточка.`);
  } else if (mode === 'check') {
    await page.clock.install();
    await signIn(login.admin);
    csrf = (await api('/api/session')).csrf;
    const columns = await api(`/api/boards/${board}/columns`);
    const startingTask = await api(`/api/tasks/${task}`);
    if (startingTask.column_id !== columns[0].id) {
      await api(`/api/tasks/${task}/move`, 'POST', {version: startingTask.version, column_id: columns[0].id});
    }
    await go(boardPath);
    await page.keyboard.press('Tab');
    await page.locator('.skip-link:focus-visible').waitFor();
    await page.keyboard.press('Enter');
    await page.locator('#workspace-content:focus').waitFor();
    assert.equal(new URL(page.url()).hash, '');
    const searchInput = page.locator('#workspace-search-input');
    const suggestions = page.locator('.search-popover');
    await searchInput.fill('ОПИ');
    await suggestions.locator('[data-search-group=boards] a').first().waitFor();
    await suggestions.locator('[data-search-group=projects] a').first().waitFor();
    assert.equal(new URL(page.url()).search, `?board_id=${board}`);
    assert.equal(await page.locator('dialog[open]').count(), 0);
    await page.locator('.topbar-stats').click();
    await suggestions.waitFor({state: 'hidden'});
    await page.keyboard.press('Control+k');
    await page.locator('#workspace-search-input:focus').waitFor();
    await searchInput.fill('несуществующий запрос 987654');
    await suggestions.getByText('Совпадений нет.').waitFor();
    await searchInput.fill(`CKKO-${task}`);
    const result = suggestions.locator(`a[href="${taskPath}"]`);
    await result.waitFor();
    await searchInput.press('ArrowDown');
    assert.equal(await result.getAttribute('aria-selected'), 'true');
    assert.equal(await searchInput.getAttribute('aria-activedescendant'), await result.getAttribute('id'));
    await searchInput.press('Escape');
    await suggestions.waitFor({state: 'hidden'});
    assert.equal(await searchInput.inputValue(), `CKKO-${task}`);
    await searchInput.click();
    await result.waitFor();
    await searchInput.press('ArrowDown');
    await searchInput.press('Enter');
    await page.frameLocator('#task-workspace iframe').locator('.task-page h1').waitFor();
    await suggestions.waitFor({state: 'hidden'});
    await page.locator('[data-workspace-close]').click();
    await page.locator('#workspace-search-input:focus').waitFor();
    assert.equal(await searchInput.getAttribute('aria-expanded'), 'false');
    await go('/admin');
    assert.equal(await searchInput.evaluate(el => getComputedStyle(el.parentElement).display), 'flex');
    await searchInput.fill('Ирина');
    await suggestions.locator('[data-search-group=people] a').first().waitFor();
    await searchInput.fill('');
    await suggestions.waitFor({state: 'hidden'});
    const disclosure = page.locator('.admin-page summary').filter({hasText: 'Активные сотрудники'}).first();
    assert.equal(await disclosure.evaluate(el => getComputedStyle(el).listStyleType), 'none');
    const closedMarker = await disclosure.evaluate(el => getComputedStyle(el, '::before').transform);
    assert.notEqual(closedMarker, 'none');
    await disclosure.focus();
    await page.keyboard.press('Enter');
    await page.locator('.admin-page details[open] > summary').filter({hasText: 'Активные сотрудники'}).first().waitFor();
    const select = page.locator('#departments select[name=lead_id]:visible').first();
    assert.equal(await select.evaluate(el => getComputedStyle(el).appearance), 'none');
    await go(boardPath);
    const taskCard = page.locator(`.card[data-id="${task}"]`);
    const avatars = taskCard.locator('.card-avatar');
    const people = taskCard.locator('.card-people > summary');
    await people.focus();
    await page.keyboard.press('Enter');
    await avatars.nth(1).waitFor();
    const rings = await avatars.evaluateAll(items => items.map(item => getComputedStyle(item).borderTopColor));
    assert.equal(new Set(rings).size, 2);
    await people.click();
    const targetList = page.locator(`#col-${columns[1].id}`);
    const [move] = await Promise.all([
      page.waitForResponse(r => r.url().endsWith(`/api/tasks/${task}/move`) && r.ok()),
      taskCard.locator('.card-inner').dragTo(targetList, {sourcePosition: {x: 4, y: 8}, targetPosition: {x: 4, y: 4}}),
    ]);
    const moved = await move.json();
    assert.equal(moved.column_id, columns[1].id);
    await targetList.locator(`[data-id="${task}"] [data-column-entered="${moved.column_entered_at}"]`).waitFor();
    const clock = taskCard.locator('[data-column-entered]');
    assert.equal(await clock.textContent(), '< 1 мин');
    await page.locator('.filter-primary input[name=q]').focus();
    await page.clock.fastForward(120_000);
    assert.equal(await clock.textContent(), '2 мин');
    await go(boardPath);
    assert.equal(await clock.getAttribute('data-column-entered'), String(moved.column_entered_at));
    assert.deepEqual(await avatars.evaluateAll(items => items.map(item => getComputedStyle(item).borderTopColor)), rings);
    await api(`/api/tasks/${task}/move`, 'POST', {version: moved.version, column_id: columns[0].id});
    await go(taskPath);
    const status = page.locator('[data-inline="status"] select');
    const original = await status.inputValue();
    const next = await status.locator('option').evaluateAll((options, original) => options.find(option => option.value !== original).value, original);
    await Promise.all([page.waitForResponse(r => r.url().endsWith(`/api/tasks/${task}/move`) && r.ok()), status.selectOption(next)]);
    assert.equal(String((await api(`/api/tasks/${task}`)).column_id), next);
    await page.locator('#status[aria-busy=false]').waitFor();
    await Promise.all([page.waitForResponse(r => r.url().endsWith(`/api/tasks/${task}/move`) && r.ok()), status.selectOption(original)]);
    await page.locator('#status[aria-busy=false]').waitFor();
    const menu = page.locator('.task-action-menu');
    await menu.locator('summary').click();
    await menu.getByRole('button', {name: 'Копировать ссылку'}).waitFor();
    await page.keyboard.press('Escape');
    assert.equal(await menu.evaluate(el => el.open), false);
    await page.locator('.task-section-nav a[href="#comments"]').click();
    await page.locator('.skip-link').focus();
    await page.keyboard.press('Enter');
    await page.locator('#workspace-content:focus').waitFor();
    assert.equal(new URL(page.url()).hash, '#comments');
    const comment = `Контрольный комментарий Playwright · ${Date.now()}`;
    await page.locator('#comments #comment-body').fill(comment);
    await page.locator('#comments button[type=submit]').click();
    await page.getByText(comment, {exact: true}).waitFor();
    await page.locator('.task-section-nav a[href="#overview"]').click();
    assert.equal(await page.locator('#comments').count(), 1);
    await page.getByText(comment, {exact: true}).waitFor();
    await go(`/tasks/${child}`);
    await page.locator('#overview #comments').waitFor();
    await page.locator('.task-section-nav a[href="#comments"]').click();
    await page.locator('[data-task-view=comments] #comments').waitFor();
    await go(focusedBoard);
    await showPanel();
    const taskFrame = page.frameLocator('#task-workspace iframe');
    await taskFrame.locator('.task-section-nav a[href="#attachments"]').click();
    await taskFrame.locator('#attachments[open]').waitFor();
    for (const width of [1440, 1280, 1024, 901, 841]) {
      await page.setViewportSize({width, height: 900});
      const layout = await page.evaluate(() => {
        const title = document.querySelector('.topbar .board-heading').getBoundingClientRect();
        const board = document.querySelector('.board-scroll').getBoundingClientRect();
        const panel = document.querySelector('#task-workspace').getBoundingClientRect();
        const actionsRight = Math.max(...[...document.querySelectorAll('.topbar .btn-topbar')].map(button => button.getBoundingClientRect().right));
        return {titleWidth: title.width, boardHeight: board.height, boardRight: board.right, panelLeft: panel.left, actionsRight};
      });
      assert(layout.titleWidth >= 150 && layout.boardHeight >= 300 && layout.actionsRight <= layout.boardRight && layout.boardRight <= layout.panelLeft + 1,
        `${width}px with open card: ${JSON.stringify(layout)}`);
    }
    await page.setViewportSize({width: 840, height: 900});
    await page.locator('.workspace-full #task-workspace iframe').waitFor();
    await page.setViewportSize({width: 1440, height: 900});
    await page.keyboard.press('Escape');
    await page.locator('#task-workspace').waitFor({state: 'hidden'});
    await page.setViewportSize({width: 360, height: 800});
    await go(boardPath);
    const taskMenu = page.locator(`.card[data-id="${task}"] .card-menu > summary`);
    const menuBox = await taskMenu.boundingBox();
    assert(menuBox.width >= 44 && menuBox.height >= 44);
    await page.locator('#btn-add-task-topbar').click();
    const title = `Мобильная задача ${Date.now()}`;
    await page.locator('#f-title').fill(title);
    await page.locator('#f-priority').selectOption('high');
    await page.locator('#task-form [data-due-preset="1"]').first().click();
    const footer = page.locator('#modal-save');
    await page.locator('#task-contents details:last-child > summary').click();
    assert((await footer.boundingBox()).y + (await footer.boundingBox()).height <= 800);
    await page.locator('#modal-save').click();
    await page.locator('.card-title').getByText(title, {exact: true}).waitFor();
    await page.locator('#btn-add-task-topbar').click();
    const target = boards['ОИКО'];
    const fields = await api(`/api/boards/${target}/task-fields`);
    const secondTitle = `${title} · другая доска`;
    await page.locator('#f-title').fill(secondTitle);
    await page.locator('#f-desc').fill('Черновик при смене доски');
    await page.locator('#f-assignee').selectOption(String(employee));
    const enteredBoard = page.locator('#f-board');
    await openDetails('#task-contents > details:first-child');
    await page.locator('#task-contents input[type=file]').setInputFiles({name: 'draft.txt', mimeType: 'text/plain', buffer: Buffer.from('Draft scope test')});
    await page.locator('#task-contents [data-create-files] li').getByText('draft.txt', {exact: false}).waitFor();
    dismissConfirmation = true;
    await enteredBoard.selectOption(String(target));
    assert.equal(await enteredBoard.inputValue(), String(board));
    assert.equal(await page.locator('#f-assignee').inputValue(), String(employee));
    dismissConfirmation = false;
    const fieldsUrl = `${origin}/api/boards/${target}/task-fields`;
    await page.route(fieldsUrl, route => route.abort());
    await enteredBoard.selectOption(String(target));
    await page.locator('#f-board-status').getByText('Не удалось открыть выбранную доску. Черновик сохранён.').waitFor();
    await page.unroute(fieldsUrl);
    assert.equal(await enteredBoard.inputValue(), String(board));
    assert.equal(await page.locator('#f-assignee').inputValue(), String(employee));
    await Promise.all([page.waitForResponse(r => r.url().endsWith(`/api/boards/${target}/task-fields`) && r.ok()), enteredBoard.selectOption(String(target))]);
    await page.locator('#f-board:not([aria-busy])').waitFor();
    assert.deepEqual(await page.locator('#f-column option').evaluateAll(options => options.map(option => Number(option.value))), fields.columns.map(column => column.id));
    assert.deepEqual((await page.locator('#f-assignee option').evaluateAll(options => options.map(option => option.value).filter(Boolean))).sort(), Object.keys(fields.assignees).sort());
    assert.equal(await page.locator('#f-assignee').inputValue(), '');
    assert.equal(await page.locator('#f-desc').inputValue(), 'Черновик при смене доски');
    await page.locator('#task-contents [data-create-files] li').getByText('draft.txt', {exact: false}).waitFor();
    const column = fields.columns[1].id;
    await page.locator('#f-column').selectOption(String(column));
    await Promise.all([page.waitForResponse(r => new URL(r.url()).pathname === '/api/tasks' && r.status() === 201), footer.click()]);
    await page.waitForURL(`**/?board_id=${target}`);
    const {tasks: [createdTask]} = await api(`/api/tasks?scope=board&board_id=${target}&q=${encodeURIComponent(secondTitle)}`);
    assert.deepEqual([createdTask.board_id, createdTask.column_id, createdTask.title], [target, column, secondTitle]);
    assert((await api(`/api/tasks/${createdTask.id}/attachments`)).attachments.some(file => file.original_filename === 'draft.txt'));
    await context.clearCookies();
    await signIn(login.employee);
    assert.equal((await page.request.get(`${origin}/api/tasks/${hidden}`)).status(), 404);
    assert.equal((await page.request.get(`${origin}/api/boards/${target}/task-fields`)).status(), 404);
    assert.equal((await page.request.get(`${origin}/api/boards/${board}/task-fields`)).status(), 404);
    assert.equal((await page.request.get(`${origin}/api/admin/registrations`)).status(), 403);
    await go('/my-tasks');
    await context.clearCookies();
    await go('/login');
    for (const language of await page.locator('.auth-lang a').evaluateAll(links => links.map(link => [link.offsetWidth, link.offsetHeight]))) {
      assert(language[0] >= 44 && language[1] >= 44);
    }
    assert.deepEqual(errors, []);
    console.log('Playwright: поиск в строке, клавиатура и фокус, раскрытие разделов, аватары, перенос и таймер, канбан с открытой карточкой, обсуждение, мобильное создание, черновик, ACL.');
  } else {
    const screens = [
      ['login', '/login'], ['board', boardPath], ['sidebar', boardPath, async width => { if (width <= 900) await page.locator('#sidebar-open').click(); }],
      ['search', boardPath, async () => {
        if (mode === 'before') await page.locator('.global-search').click();
        await page.locator('#workspace-search input').fill(mode === 'before' ? `CKKO-${task}` : 'ОПИ');
        await page.locator('.search-results a').first().waitFor();
      }],
      ['filters', `${boardPath}&q=Сверка`, () => openDetails('.task-filters details')], ['table', `/tasks?board_id=${board}`],
      ['mine', '/my-tasks'], ['assigned', '/assigned-by-me'], ['empty-results', `/tasks?board_id=${board}&q=unmatched-ux-987654`],
      ['task', taskPath, async () => {
        await openDetails('#checklists');
        await page.locator('#checklists').getByText('Сверить итоговую таблицу', {exact: true}).waitFor();
      }], ['child', `/tasks/${child}`], ['discussion', `${taskPath}#comments`, () => page.locator('#comments li').first().waitFor()],
      ['files', `${taskPath}#attachments`, () => page.locator('#attachments li').first().waitFor()], ['effort', `${taskPath}#effort`], ['activity', `${taskPath}#history`],
      ['panel', focusedBoard, showPanel], ['create', boardPath, () => page.locator('#btn-add-task-topbar').click()], ['edit', focusedBoard, async () => {
        const card = page.locator(`.card[data-id="${task}"]`); await card.locator('.card-menu > summary').click(); await card.locator('.btn-edit').click();
      }], ['share', boardPath, () => page.locator('#btn-share').click()], ['analytics', `/analytics?${range}`], ['workload', `/workload?${range}`],
      ['calendar', `/work-calendars/${lead}?${range}`], ['archive', '/archive'], ['admin', '/admin'], ['notifications', '/notifications'],
    ];
    for (const width of widths) {
      await page.setViewportSize({width, height: 900});
      if (width === widths[0]) {
        await go('/login');
        await page.screenshot({path: join(output, mode, `login-${width}.png`), animations: 'disabled'});
        await signIn(login.admin);
        csrf = (await api('/api/session')).csrf;
        const seedColumns = await api(`/api/boards/${board}/columns`);
        const existing = (await api(`/api/tasks/${task}/comments`)).comments;
        if (!existing.length) {
          for (let i = 0; i < 48; i++) await api('/api/tasks', 'POST', {board_id: board, column_id: seedColumns[i % 3].id,
            priority: ['medium', 'high', 'low', 'medium'][i % 4], title: i % 4 === 0 ? `Согласовать изменения в реестре и сверить итоговые показатели по всем подразделениям за отчётный период · ${i + 1}` : `Проверить выгрузку · ${i + 1}`});
          const first = await api(`/api/tasks/${task}/comments`, 'POST', {body: 'Проверила исходные записи. У двух строк расходится дата закрытия; сверим с журналом перед публикацией.'}, 'ux-comment-1');
          await api(`/api/tasks/${task}/comments`, 'POST', {body: 'Согласовано. Выложим результаты после второй сверки.', parent_id: first.id}, 'ux-comment-2');
          await api(`/api/tasks/${task}/attachments`, 'POST', {links: ['https://example.com/ux-fixture'], draft: false}, 'ux-link');
          await api(`/api/tasks/${task}/attachments`, 'POST', undefined, 'ux-file', {files: {name: 'сводка-по-отделам.txt', mimeType: 'text/plain', buffer: Buffer.from('Synthetic pilot.\n')}});
        }
        const {checklists} = await api(`/api/tasks/${task}/checklists`);
        const list = checklists.find(list => list.title === 'Перед публикацией') ?? await api(`/api/tasks/${task}/checklists`, 'POST',
          {title: 'Перед публикацией', version: (await api(`/api/tasks/${task}`)).version});
        if (!list.items?.length) await api(`/api/checklists/${list.id}/items`, 'POST',
          {body: 'Сверить итоговую таблицу', version: (await api(`/api/tasks/${task}`)).version});
        const seeded = (await api(`/api/tasks?scope=board&board_id=${board}&limit=100`)).tasks;
        for (const item of seeded) {
          const label = item.title.match(/^(?:Проверить выгрузку|Согласовать изменения в реестре.+) · (\d+)$/);
          if (!label) continue;
          const index = Number(label[1]) - 1;
          const column = seedColumns[index % 3].id;
          if (item.column_id !== column) await api(`/api/tasks/${item.id}/move`, 'POST', {version: item.version, column_id: column});
        }
      }
      for (const [name, path, setup] of screens) {
        if (name === 'login') continue;
        try {
          await go(path);
          if (setup) await setup(width);
          const boxes = await page.evaluate(() => {
            const modal = document.querySelector('dialog[open], .modal-backdrop:not([style*="display:none"]):not([style*="display: none"]) .modal');
            const footer = modal?.querySelector('.modal-ft');
            const panel = document.querySelector('#task-workspace iframe:not([hidden])')?.contentDocument?.documentElement;
            const search = document.querySelector('.search-popover:not([hidden])')?.getBoundingClientRect();
            return {pageWidth: document.documentElement.scrollWidth, modalOverflow: modal ? Math.max(0, modal.scrollWidth - modal.clientWidth) : 0,
              panelOverflow: panel ? Math.max(0, panel.scrollWidth - panel.clientWidth) : 0, footerBottom: footer?.getBoundingClientRect().bottom,
              searchOverflow: search ? Math.max(0, -search.left, search.right - innerWidth, search.bottom - innerHeight) : 0,
              out: [...document.querySelectorAll('main button, main select, main input')].filter(el => el.getClientRects().length && !el.closest('.board-scroll,.task-table-wrap,.report-table-wrap') && el.getBoundingClientRect().right > innerWidth + 2).slice(0, 5).map(el => el.id || el.textContent.trim().slice(0, 35))};
          });
          if (width === 1440 || width === 360) await page.screenshot({path: join(output, mode, `${name}-${width}.png`), animations: 'disabled'});
          metrics.push({name, width, ...boxes});
        } catch (error) { metrics.push({name, width, error: String(error.message).split('\n')[0]}); }
      }
      console.log(`${mode} ${width}px`);
    }
    await context.clearCookies();
    await go('/login');
    await page.setViewportSize({width: 360, height: 900});
    await page.screenshot({path: join(output, mode, 'login-360.png'), animations: 'disabled'});
    await Bun.write(join(output, `${mode}.json`), JSON.stringify({metrics, errors}, null, 2));
    const failures = metrics.filter(row => row.error || row.pageWidth > row.width + 2 || row.modalOverflow > 1 || row.panelOverflow > 1 || row.searchOverflow > 1 || row.out?.length);
    console.log(`${metrics.length} измерений; ${failures.length} ошибок сценариев/выходов за ширину; ${errors.length} ошибок JS/HTTP.`);
    if (mode === 'after' && (failures.length || errors.length)) process.exitCode = 1;
  }
} finally {
  await browser.close();
}

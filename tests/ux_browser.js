import assert from 'node:assert/strict';
import {join, resolve} from 'node:path';

const [mode, output, playwrightPath, axePath] = Bun.argv.slice(2);
assert(['before', 'after', 'check', 'avatars', 'accessibility', 'audit-fix'].includes(mode));
const {chromium} = await import(resolve(playwrightPath));
const port = {'audit-fix': 15614, accessibility: 15611, avatars: 15610, before: 15603}[mode] ?? 15604;
const origin = `http://localhost:${port}`;
const container = {accessibility: `ccko-impeccable-${port}`, avatars: `ccko-avatars-regression-${port}`, 'audit-fix': `ccko-ux-regression-${port}`}[mode] ??
  `ccko-ux-pass-${mode === 'before' ? 'before' : 'after'}-${port}`;
const fixture = await Bun.file('tests/stage4_fixture.py').text();
const loginFixture = () => {
  const proc = Bun.spawnSync(['docker', 'exec', '-i', container, 'python', '-', 'login', mode === 'audit-fix' ? '/data/fixture.json' : '/data/ux.json'], {stdin: Buffer.from(fixture)});
  assert.equal(proc.exitCode, 0, proc.stderr.toString());
  return JSON.parse(proc.stdout.toString());
};
const {task, child, admin, lead, employee, start, end, hidden, users, boards, login} = loginFixture();
const widths = [1440, 360, 1920, 1280, 1024, 768, 430, 390];
const board = boards['ОПИ'];
const boardPath = `/?board_id=${board}`;
const taskPath = `/tasks/${task}`;
const focusedBoard = `${boardPath}&q=CKKO-${task}`;
const range = `from=${start}&to=${end}`;
const browser = await chromium.launch({channel: 'chrome', args: ['--disable-background-networking']});
const context = await browser.newContext({viewport: {width: 1440, height: 900}, hasTouch: ['audit-fix', 'avatars'].includes(mode)});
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
  if (mode === 'audit-fix') {
    await signIn(login.admin);
    csrf = (await api('/api/session')).csrf;
    const scan = async (label, rules) => {
      if (!axePath) return;
      await page.addScriptTag({path: resolve(axePath)});
      const {violations, incomplete} = await page.evaluate(async () => {
        const result = await axe.run({runOnly: ['wcag2a', 'wcag2aa', 'wcag21a', 'wcag21aa', 'wcag22aa', 'best-practice']});
        const summarize = items => Object.fromEntries(items.map(item => [item.id, item.nodes.map(node => node.target)]));
        return {violations: summarize(result.violations), incomplete: summarize(result.incomplete)};
      });
      console.log(`axe ${label}: violations=${JSON.stringify(violations)}; incomplete=${Object.keys(incomplete).join(',')}`);
      for (const rule of rules) assert(!(rule in violations), `${label}: ${rule}`);
    };
    const verifyModal = async (id, initial, returned) => {
      const dialog = page.locator(`dialog#${id}[open]`);
      await dialog.locator(`${initial}:focus`).waitFor();
      assert(await dialog.getAttribute('aria-labelledby'));
      for (const key of ['Tab', 'Shift+Tab']) {
        for (let i = 0; i < 10; i++) {
          await page.keyboard.press(key);
          assert(await dialog.evaluate(el => el.contains(document.activeElement) || document.activeElement === document.body), `${id}: ${key} reached the background`);
        }
      }
      await dialog.locator(initial).focus();
      await page.keyboard.press('Escape');
      await dialog.waitFor({state: 'hidden'});
      await returned.and(page.locator(':focus')).waitFor();
    };
    const columns = page.locator('.column[data-col-id]');
    const order = () => columns.evaluateAll(items => items.map(item => Number(item.dataset.colId)));
    const orderPath = `/api/boards/${board}/columns/order`;
    const reorder = async (act, expected, status = 200) => {
      const pending = page.waitForResponse(response => new URL(response.url()).pathname === orderPath);
      await act();
      assert.equal((await pending).status(), status);
      await page.waitForFunction(ids => [...document.querySelectorAll('.column[data-col-id]')].every((item, index) => Number(item.dataset.colId) === ids[index]), expected);
    };
    for (const width of [1440, 375, 320]) {
      await page.setViewportSize({width, height: 900});
      await go(boardPath);
      const add = page.locator('#btn-add-column');
      await add.press('Enter');
      await verifyModal('add-col-modal', '#add-col-name-input', add);
      await add.press('Enter');
      await page.locator('#btn-column-templates').press('Enter');
      await verifyModal('column-template-modal', '#column-template-select', add);
      await add.press('Enter');
      await page.locator('#add-col-name-input').fill('Несохранённый столбец');
      dismissConfirmation = true;
      await page.keyboard.press('Escape');
      assert.equal(await page.locator('#add-col-modal[open] #add-col-name-input').inputValue(), 'Несохранённый столбец');
      dismissConfirmation = false;
      await page.keyboard.press('Escape');
      await add.and(page.locator(':focus')).waitFor();

      const card = page.locator(`.card[data-id="${task}"]`);
      await card.locator('.card-menu summary').press('Enter');
      const archive = card.locator('.btn-delete');
      await archive.press('Enter');
      await verifyModal('confirm-dialog', '#confirm-cancel', archive);

      if (width <= 375) await page.locator('#sidebar-open').press('Enter');
      const newBoard = page.locator('#btn-add-board');
      await newBoard.press('Enter');
      await page.locator('#board-modal').getByRole('textbox', {name: 'Название доски'}).waitFor();
      await page.locator('#board-modal .color-swatch').nth(1).press('Enter');
      assert.equal(await page.locator('#board-modal .color-swatch[aria-pressed=true]').count(), 1);
      await page.locator('#board-modal .color-swatch').first().press('Enter');
      await verifyModal('board-modal', '.color-swatch[aria-pressed=true]', width <= 375 ? page.locator('#sidebar-open') : newBoard);

      const original = await order();
      const swapped = [original[1], original[0], ...original.slice(2)];
      const first = page.locator(`#column-${original[0]}`);
      assert.equal(await first.locator('[data-column-step="-1"]').getAttribute('aria-disabled'), 'true');
      const moveRight = first.locator('[data-column-step="1"]');
      await reorder(() => width === 1440 ? moveRight.click() : moveRight.tap(), swapped);
      await go(boardPath);
      assert.deepEqual(await order(), swapped);
      await reorder(() => first.locator('.column-move-handle').press('ArrowLeft'), original);
      await page.locator('#btn-add-column').press('Enter');
      await page.screenshot({path: join(output, `fix-dialog-${width}.png`), animations: 'disabled'});
      await scan(`dialog-${width}`, ['button-name', 'label', 'aria-dialog-name']);
      await page.keyboard.press('Escape');
    }
    const original = await order();
    const changed = [...original.slice(1), original[0]];
    await api(orderPath, 'PUT', {previous_column_ids: original, column_ids: changed});
    await reorder(() => columns.first().locator('[data-column-step="1"]').tap(), original, 409);
    await page.locator('.toast-error').waitFor();
    assert.deepEqual(await order(), original);
    await api(orderPath, 'PUT', {previous_column_ids: changed, column_ids: original});

    await page.setViewportSize({width: 1440, height: 900});
    await go(boardPath);
    const handle = columns.first().locator('.column-move-handle');
    const from = await handle.boundingBox();
    const to = await columns.nth(1).locator('.column-header').boundingBox();
    await reorder(async () => {
      await page.mouse.move(from.x + from.width / 2, from.y + from.height / 2);
      await page.mouse.down();
      await page.mouse.move(to.x + to.width * .75, to.y + to.height / 2, {steps: 12});
      await page.mouse.up();
    }, [original[1], original[0], ...original.slice(2)]);
    await reorder(() => handle.press('ArrowRight'), original);

    const add = page.locator('#btn-add-column');
    await add.click();
    await page.getByLabel('Название столбца', {exact: true}).fill('Регрессия UX');
    await page.locator('#add-col-modal-save').click();
    const added = columns.filter({hasText: 'Регрессия UX'});
    await added.waitFor();
    await add.and(page.locator(':focus')).waitFor();
    const rename = added.locator('.col-rename-btn');
    await rename.click();
    await verifyModal('col-modal', '#col-name-input', rename);
    await rename.click();
    await page.locator('#col-name-input').fill('Новый статус UX');
    await page.locator('#col-modal-save').click();
    const renamed = columns.filter({hasText: 'Новый статус UX'});
    await renamed.waitFor();
    await renamed.locator('.col-delete-btn').click();
    await page.locator('#confirm-ok').click();
    await renamed.waitFor({state: 'detached'});
    await add.and(page.locator(':focus')).waitFor();

    await page.setViewportSize({width: 320, height: 900});
    await go(`/tasks?board_id=${board}`);
    await page.locator('.task-filters summary').click();
    assert(await page.locator('.task-filters label:has(input[type=checkbox])').evaluateAll(labels => labels.every(label => label.offsetHeight >= 24)));
    const search = page.locator('#workspace-search-input');
    await search.fill(`CKKO-${task}`);
    await page.locator('.search-results [role=option]').first().waitFor();
    assert(await page.evaluate(() => document.querySelector('.search-popover').getBoundingClientRect().bottom <= document.querySelector('#workspace-content .workspace-views').getBoundingClientRect().top));
    await page.screenshot({path: join(output, 'fix-search-320.png'), animations: 'disabled'});
    await search.press('Escape');
    await search.and(page.locator(':focus')).waitFor();
    await scan('list-320', ['landmark-unique', 'label-content-name-mismatch']);

    await go('/set-lang/en');
    for (const [path, status, target] of [
      [`${boardPath}&sort=invalid`, 400, boardPath],
      [`/tasks?board_id=${board}&sort=invalid`, 400, `/tasks?board_id=${board}`],
      ['/analytics?from=2026-12-07&to=2026-12-01', 400, '/analytics'],
      ['/tasks/999999', 404, '/'], ['/?board_id=999999', 404, '/'],
    ]) {
      assert.equal((await page.goto(origin + path)).status(), status);
      assert.equal(await page.locator('html').getAttribute('lang'), 'en');
      assert(await page.locator('main h1').innerText());
      assert(await page.title());
      assert.equal(await page.locator('.error-actions a').first().getAttribute('href'), target);
    }
    await go(boardPath);
    await page.locator('#sidebar-open').press('Enter');
    await page.locator('#btn-add-board').press('Enter');
    const longBoard = `${'W'.repeat(46)}${Date.now()}`;
    await page.getByRole('textbox', {name: 'Board name'}).fill(longBoard);
    const boardResponse = page.waitForResponse(response => response.request().method() === 'POST' && response.url().endsWith('/api/boards'));
    await page.locator('#board-modal-save').press('Enter');
    assert.equal((await boardResponse).status(), 201);
    await page.waitForURL(url => url.searchParams.get('board_id') !== String(board));
    const newBoardId = new URL(page.url()).searchParams.get('board_id');
    assert.match(newBoardId, /^\d+$/);
    const boardHeading = page.locator('.board-identity .board-heading');
    const boardHeight = (await boardHeading.boundingBox()).height;
    await page.getByText('Full board name', {exact: true}).click();
    assert((await boardHeading.boundingBox()).height > boardHeight);
    assert.equal(await boardHeading.textContent(), longBoard);
    assert.equal(await page.evaluate(() => document.documentElement.scrollWidth), 320);
    await go(`/?board_id=${newBoardId}&board_action=edit`);
    const archiveBoard = page.locator('#board-delete-btn');
    await archiveBoard.press('Enter');
    await verifyModal('confirm-dialog', '#confirm-cancel', archiveBoard);
    await archiveBoard.press('Enter');
    await page.getByRole('button', {name: 'Archive', exact: true}).click();
    await page.waitForURL(`${origin}/`);
    assert.equal((await page.request.get(`${origin}/?board_id=${newBoardId}`)).status(), 404);
    const longTitle = 'LongTask'.repeat(24);
    const stored = await api('/api/tasks', 'POST', {board_id: board, title: longTitle, description: '**Emphasis** and [a link](https://example.com)'});
    assert.equal(stored.description_preview, 'Emphasis and a link');
    await go(boardPath);
    const created = page.locator(`.card[data-id="${stored.id}"]`);
    assert.equal(await created.locator('.card-desc').textContent(), stored.description_preview);
    await page.evaluate(dto => replaceCard(dto), stored);
    assert.equal(await created.locator('.card-desc').textContent(), stored.description_preview);
    await go(`/tasks/${stored.id}`);
    const heading = page.locator('h1.long-text');
    const shortened = (await heading.boundingBox()).height;
    await page.getByText('Full task title', {exact: true}).click();
    assert((await heading.boundingBox()).height > shortened);
    assert.equal(await heading.textContent(), longTitle);
    await go(`${taskPath}?section=comments`);
    await page.getByText('Send', {exact: true}).waitFor();
    await page.getByRole('link', {name: 'Files', exact: true}).click();
    await page.getByRole('button', {name: 'Upload files', exact: true}).waitFor();
    await page.getByRole('link', {name: 'Effort', exact: true}).click();
    await page.getByText('Task estimate', {exact: true}).waitFor();
    await scan('effort-320', ['target-size']);
    await page.getByRole('link', {name: 'Activity', exact: true}).click();
    await page.locator('#history .event-log li').first().waitFor();
    const longComment = `${Date.now()}${'LongComment'.repeat(120)}`;
    const savedComment = await api(`/api/tasks/${task}/comments`, 'POST', {body: longComment});
    await go(`${taskPath}?section=comments`);
    const entry = page.locator(`#comment-${savedComment.id}`);
    const comment = entry.locator('.long-text');
    await comment.waitFor();
    const collapsed = (await comment.boundingBox()).height;
    await entry.getByText('Read full comment', {exact: true}).click();
    assert((await comment.boundingBox()).height > collapsed);
    assert.equal(await comment.textContent(), longComment);
    await go(`/work-calendars/${admin}?${range}`);
    await page.getByText('Daily capacity', {exact: true}).waitFor();
    await go(`/analytics?${range}`);
    await page.getByText('Weekly plan, actual time and capacity', {exact: true}).waitFor();
    await go('/admin');
    await page.getByText('Access requests', {exact: false}).first().waitFor();
    await signIn(login.director);
    await go(boardPath);
    assert.equal(await page.locator('[data-column-step], .column-move-handle').count(), 0);
    await signIn(login.employee);
    assert.equal((await page.goto(`${origin}/admin`)).status(), 403);
    assert.match(await page.locator('main h1').textContent(), /Admin access required/);
    const missingTask = await page.request.get(`${origin}/tasks/999999`);
    const privateTask = await page.request.get(`${origin}/tasks/${hidden}`);
    assert.equal(privateTask.status(), 404);
    assert.equal(await privateTask.text(), await missingTask.text());
    assert.equal((await page.request.get(`${origin}/api/tasks/${hidden}`)).headers()['content-type'], 'application/json');
    assert.deepEqual(errors, []);
    console.log('Audit regression: dialogs and drafts at 1440/375/320; click/tap/keyboard/drag column order and real 409; mobile search targets, localized errors, long title and comment, shared Markdown preview; EN forms and negative ACL.');
  } else if (mode === 'accessibility') {
    await go('/login');
    assert.equal(await page.getByRole('link', {name: 'RU — Русский'}).count(), 1);
    assert.equal(await page.getByRole('link', {name: 'EN — English'}).count(), 1);
    await signIn(login.admin);
    csrf = (await api('/api/session')).csrf;
    const share = page.getByRole('dialog', {name: 'Поделиться доской'});
    const launch = page.locator('#btn-share');
    const invite = share.locator('#invite-username');
    const membersPath = `/api/boards/${board}/members`;
    const members = await api(membersPath);
    assert(members.filter(member => member.role === 'viewer' && !member.username).length > 1);
    for (const width of widths) {
      await page.setViewportSize({width, height: 900});
      await go(focusedBoard);
      const card = page.locator(`.card[data-id="${task}"]`);
      for (const dynamic of [false, true]) {
        if (dynamic) await page.evaluate(dto => replaceCard(dto), await api(`/api/tasks/${task}`));
        assert.equal(await card.locator('.card-sender').getAttribute('title'), 'От: Анна Соколова');
        assert.equal(await card.locator('.card-sender .avatar').getAttribute('data-initials'), 'АС');
        const sizes = await card.locator('.card-number, .card-title, .card-meta-row > a').evaluateAll(links =>
          links.map(link => [link.offsetWidth, link.offsetHeight]));
        assert(sizes.length > 2 && sizes.every(([w, h]) => w >= 24 && h >= 24), `${width}px, dynamic=${dynamic}: ${JSON.stringify(sizes)}`);
      }
      assert.equal(await page.getByRole('button', {name: 'Задача', exact: true}).count(), 1);
      await launch.press('Enter');
      await share.getByRole('button', {name: 'Закрыть', exact: true}).waitFor();
      await page.locator('#share-modal-close:focus-visible').waitFor();
      for (const key of ['Shift+Tab', 'Tab']) {
        for (let i = 0; i < 10; i++) {
          await page.keyboard.press(key);
          assert(await share.evaluate(el => el.contains(document.activeElement) || document.activeElement === document.body),
            `${width}px: ${key} left dialog for the page`);
        }
      }
      assert.equal(await page.evaluate(() => document.documentElement.scrollWidth), width);
      const footer = await share.locator('.modal-ft').boundingBox();
      assert(footer.y >= 0 && footer.y + footer.height <= 900);
      await page.keyboard.press('Escape');
      await page.locator('#btn-share:focus').waitFor();
      await page.locator('#share-modal').waitFor({state: 'hidden'});
    }
    await go(boardPath);
    const addInColumn = page.locator('.column-create').first();
    const quickCreate = page.locator('#task-operation');
    await addInColumn.press('Enter');
    await quickCreate.locator('[name=title]').waitFor();
    await page.keyboard.press('Escape');
    await quickCreate.waitFor({state: 'hidden'});
    const filterToggle = page.locator('#board-filter-toggle');
    const boardFilters = page.locator('#board-filters');
    const boardQuery = boardFilters.locator('[name=q]');
    const assignees = page.getByRole('navigation', {name: 'Исполнители'});
    const allAssignees = assignees.getByRole('link', {name: 'Все', exact: true});
    const coAssignee = assignees.getByRole('link', {name: 'Олег Власов', exact: true});
    const taskCard = page.locator(`.card[data-id="${task}"]`);
    const childCard = page.locator(`.card[data-id="${child}"]`);
    for (const width of [1440, 390, 360]) {
      await page.setViewportSize({width, height: 900});
      await go(boardPath);
      assert.equal(await allAssignees.getAttribute('aria-current'), 'true');
      await boardFilters.waitFor({state: 'hidden'});
      assert.equal(await page.evaluate(() => document.documentElement.scrollWidth), width);
      if (width !== 360) await page.screenshot({path: join(output, `board-people-${width}.png`), animations: 'disabled'});
      await filterToggle.press('Enter');
      await boardFilters.locator('[name=priority]').waitFor();
      assert.equal(await filterToggle.getAttribute('aria-expanded'), 'true');
      const apply = await boardFilters.getByRole('button', {name: 'Применить'}).boundingBox();
      assert(apply.y >= 0 && apply.y + apply.height < 900);
      assert.equal(await page.evaluate(() => document.documentElement.scrollWidth), width);
      if (width !== 360) await page.screenshot({path: join(output, `board-filters-${width}.png`), animations: 'disabled'});
      await boardQuery.focus();
      await page.keyboard.press('Escape');
      await filterToggle.and(page.locator(':focus')).waitFor();
      await boardFilters.waitFor({state: 'hidden'});
      assert.equal(await filterToggle.getAttribute('aria-expanded'), 'false');
      await coAssignee.click();
      await page.waitForURL(url => url.searchParams.get('assignee_id') === String(employee));
      assert.equal(await coAssignee.getAttribute('aria-current'), 'true');
      await taskCard.waitFor();
      await childCard.waitFor();
      await assignees.getByRole('link', {name: 'Ирина Мельникова', exact: true}).click();
      await page.waitForURL(url => url.searchParams.get('assignee_id') === String(lead));
      await taskCard.waitFor();
      assert.equal(await childCard.count(), 0);
    }
    await go(`${focusedBoard}&unassigned=1`);
    assert.equal(await taskCard.count(), 0);
    await coAssignee.click();
    await page.waitForURL(url => url.searchParams.get('assignee_id') === String(employee));
    assert.equal(new URL(page.url()).searchParams.get('q'), `CKKO-${task}`);
    assert(!new URL(page.url()).searchParams.has('unassigned'));
    assert.equal(await page.locator('.card').count(), 1);
    await allAssignees.click();
    await page.waitForURL(url => !url.searchParams.has('assignee_id'));
    assert.equal(new URL(page.url()).searchParams.get('q'), `CKKO-${task}`);
    assert.equal(await allAssignees.getAttribute('aria-current'), 'true');
    await go(boardPath);
    await boardQuery.waitFor({state: 'hidden'});
    await filterToggle.press('Enter');
    await boardQuery.fill(`CKKO-${task}`);
    await boardQuery.press('Enter');
    await page.waitForURL(url => url.searchParams.get('q') === `CKKO-${task}`);
    await boardQuery.waitFor({state: 'hidden'});
    assert.match(await filterToggle.locator('.badge').innerText(), /^1\b/);
    assert.equal(await page.locator('.card').count(), 1);
    const menu = page.locator(`.card[data-id="${task}"] .card-menu`);
    await menu.locator('summary').press('Enter');
    await menu.getByRole('button', {name: 'Редактировать'}).press('Enter');
    await page.locator('#task-modal[open] #f-sender .avatar').waitFor();
    await page.keyboard.press('Escape');
    await page.locator('#task-modal').waitFor({state: 'hidden'});
    for (const width of [1440, 360]) {
      await page.setViewportSize({width, height: 640});
      await go(focusedBoard);
      if (width <= 900) await page.locator('#sidebar-open').press('Enter');
      assert.match(await page.locator('.sidebar-logo').ariaSnapshot(), /ЦККО.*Таск-трекер/);
      assert.match(await page.locator('#profile-menu > summary').ariaSnapshot(), /Анна Соколова.*Администратор/s);
      const menu = page.locator('.nav-board-menu:visible').filter({has: page.locator('[data-board-access]')}).first();
      await menu.locator('summary').press('Enter');
      await menu.locator('[data-board-access]').press('Enter');
      await share.waitFor();
      const done = share.getByRole('button', {name: 'Готово'});
      assert((await done.boundingBox()).y + (await done.boundingBox()).height <= 640);
      dismissConfirmation = true;
      await invite.fill('черновик');
      await page.keyboard.press('Escape');
      assert(await share.isVisible());
      assert.equal(await invite.inputValue(), 'черновик');
      dismissConfirmation = false;
      await page.keyboard.press('Escape');
      await share.waitFor({state: 'hidden'});
      await (width <= 900 ? page.locator('#sidebar-open:focus') : menu.locator('summary:focus')).waitFor();
    }
    await launch.press('Enter');
    for (const member of members) {
      const row = share.locator(`.member-row[data-user-id="${member.user_id}"]`);
      assert.equal(await row.locator('.member-name').textContent(), member.username ? `@${member.username}` : `#${member.user_id}`);
      assert.equal(await row.locator('.member-role').textContent(), member.role === 'viewer' ? 'Чтение' : 'Редактирование');
    }
    const inviteButton = share.getByRole('button', {name: 'Пригласить'});
    await invite.fill(`#${Math.max(...users) + 100}`);
    await inviteButton.click();
    await share.getByRole('status').getByText(/не найден/).waitFor();
    const recipient = users.find(id => id !== admin && !members.some(member => member.user_id === id));
    const row = share.locator(`.member-row[data-user-id="${recipient}"]`);
    await invite.fill(`#${recipient}`);
    await inviteButton.click();
    await row.getByText('Редактирование', {exact: true}).waitFor();
    assert.equal((await api(membersPath)).find(member => member.user_id === recipient).role, 'editor');
    await share.getByRole('button', {name: 'Готово'}).click();
    await launch.waitFor({state: 'visible'});
    await launch.press('Enter');
    const revoke = row.getByRole('button', {name: `Отозвать доступ: #${recipient}`});
    dismissConfirmation = true;
    await revoke.click();
    assert.equal(await row.count(), 1);
    dismissConfirmation = false;
    await Promise.all([page.waitForNavigation(), revoke.click()]);
    assert(!(await api(membersPath)).some(member => member.user_id === recipient));
    await context.clearCookies();
    await signIn(login.employee);
    await go(boardPath);
    assert.equal(await launch.count(), 0);
    assert.equal((await page.request.get(origin + membersPath)).status(), 403);
    await page.route('**/api/avatars/*', route => route.fulfill({status: 404}));
    await go('/my-tasks');
    const headerAvatar = page.locator('.header-avatar');
    assert(await headerAvatar.evaluate(el => getComputedStyle(el, '::before').content.includes(JSON.stringify(el.dataset.initials))));
    assert.deepEqual(errors, []);
    console.log(`Playwright: быстрые фильтры, соисполнители и сочетание фильтров; доступ к доске, фокус, подтверждения и ссылки карточек на ${widths.length} ширинах; приглашение, отзыв и 403 для читателя.`);
  } else if (mode === 'avatars') {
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
    await page.locator('.topbar-board-name').click();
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

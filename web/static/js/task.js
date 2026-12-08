const taskCsrf = document.querySelector('meta[name="csrf-token"]');
const taskActor = Number(document.querySelector('meta[name="actor-id"]').content);

const commentsPanel = document.querySelector('#comments');
const commentPath = `/api/tasks/${commentsPanel.dataset.task}`;
const commentItems = commentsPanel.querySelector('ol');
const commentStatus = commentsPanel.querySelector('[role="status"]');
const commentForm = commentsPanel.querySelector('form');
const commentText = commentForm.elements.body;
const commentSend = commentForm.querySelector('[type="submit"]');
const commentError = commentForm.querySelector('[role="alert"]');
const commentTarget = commentForm.querySelector('[data-comment-target]');
const mentionOptions = commentForm.querySelector('[data-mention-options]');
const mentionStatus = commentForm.querySelector('[data-mention-status]');
const mentionChips = commentForm.querySelector('[data-selected-mentions]');
const commentMore = commentsPanel.querySelector('[data-more]');
const commentCancel = commentForm.querySelector('[data-comment-cancel]');
const subscription = commentsPanel.querySelector('[data-subscription]');
let nextComment;
let commentKey = crypto.randomUUID();
let replyTo;
let editingComment;
let canComment = false;
let commentRequest = 0;
let mentionRequest = 0;
let selectedMentions = [];
let renewCommentSession = false;
const draftPicker = setupAttachmentPicker(commentForm.querySelector('[data-picker]'), true, () => {});

function resetComment(reply, original) {
  replyTo = reply;
  editingComment = original;
  commentText.value = original?.body ?? '';
  selectedMentions = original?.mentions ?? [];
  commentTarget.textContent = original ? `${taskText('Редактирование', 'Editing')} #${original.id}` : reply ? `${taskText('Ответ на комментарий', 'Replying to comment')} #${reply.id} · ${reply.author}` : '';
  commentSend.textContent = original ? taskText('Сохранить', 'Save') : taskText('Отправить', 'Send');
  commentCancel.hidden = !original && !reply;
  commentError.textContent = '';
  commentKey = crypto.randomUUID();
  draftPicker.reset();
  mentionOptions.hidden = true;
  renderMentions();
  watchForm(commentForm, commentSnapshot);
}

function commentSnapshot() {
  return JSON.stringify([commentText.value, selectedMentions.map(person => person.id), draftPicker.snapshot()]);
}

function renderMentions() {
  mentionChips.replaceChildren(...selectedMentions.map(person => {
    const button = Object.assign(document.createElement('button'), {type: 'button', className: 'btn-ghost', textContent: `@${person.name} ×`});
    button.onclick = () => { selectedMentions = selectedMentions.filter(entry => entry.id !== person.id); renderMentions(); };
    return button;
  }));
}

async function loadComments(cursor = null) {
  const seq = ++commentRequest;
  commentMore.disabled = true;
  commentStatus.textContent = taskText('Загрузка…', 'Loading…');
  try {
    const data = await taskRequest(`${commentPath}/comments${cursor ? `?cursor=${cursor}` : ''}`);
    if (seq !== commentRequest || !commentsPanel.open) return;
    canComment = Boolean(data.can_comment);
    document.querySelectorAll('[data-comment-count]').forEach(label => { label.textContent = data.comment_count; });
    if (canComment) commentForm.hidden = false;
    else if (!isDirty(commentForm)) commentForm.hidden = true;
    if (!cursor) commentItems.replaceChildren();
    for (const comment of data.comments) {
      const item = document.createElement('li');
      item.id = `comment-${comment.id}`;
      item.tabIndex = -1;
      const heading = document.createElement('strong');
      const time = new Date(comment.created_at).toLocaleString(taskText('ru-RU', 'en-GB'));
      heading.textContent = `${comment.author} · ${time}${comment.edited_at ? taskText(' · изменён', ' · edited') : ''}${comment.unread ? taskText(' · новый', ' · unread') : ''}`;
      const text = Object.assign(document.createElement('p'), {textContent: comment.body ?? taskText('Комментарий удалён.', 'Comment deleted.')});
      item.append(heading, text);
      if (text.textContent.length > 420) {
        text.classList.add('long-text');
        const toggle = Object.assign(document.createElement('details'), {className: 'long-text-toggle'});
        const summary = document.createElement('summary');
        summary.append(
          Object.assign(document.createElement('span'), {className: 'when-closed', textContent: taskText('Весь комментарий', 'Read full comment')}),
          Object.assign(document.createElement('span'), {className: 'when-open', textContent: taskText('Свернуть комментарий', 'Collapse comment')}),
        );
        toggle.append(summary);
        item.append(toggle);
      }
      if (comment.parent_id) {
        const quote = document.createElement('blockquote');
        const label = `↳ ${comment.parent_author || `#${comment.parent_id}`}`;
        const parent = Object.assign(document.createElement('button'), {type: 'button', className: 'btn-ghost', textContent: label});
        parent.onclick = async () => {
          const id = `comment-${comment.parent_id}`;
          if (!document.getElementById(id) && !commentMore.hidden && !commentMore.disabled) await loadComments(nextComment);
          const target = document.getElementById(id);
          if (target) target.focus();
          else if (!commentMore.hidden) commentMore.focus();
          else parent.focus();
        };
        quote.append(parent, ` ${comment.parent_excerpt ?? taskText('Исходный комментарий удалён.', 'Original comment was deleted.')}`);
        item.insertBefore(quote, text);
      }
      if (comment.mentions.length) item.append(Object.assign(document.createElement('span'), {textContent: comment.mentions.map(person => `@${person.name}`).join(' · ')}));
      if (comment.attachments.length) {
        const list = Object.assign(document.createElement('ul'), {className: 'attachment-list'});
        renderAttachments(list, comment.attachments, loadComments);
        item.append(list);
      }
      const actions = document.createElement('div');
      item.append(actions);
      if (canComment && !comment.deleted_at) {
        for (const [label, action, deleting] of [
          ...(!comment.parent_id ? [[taskText('Ответить', 'Reply'), () => resetComment(comment)]] : []),
          ...(comment.author_id === taskActor ? [[taskText('Изменить', 'Edit'), () => resetComment(null, comment)], [taskText('Удалить', 'Delete'), async () => {
            if (!window.confirm(taskText('Удалить комментарий? Ответы останутся.', 'Delete this comment? Replies will be kept.'))) return;
            try {
              await taskRequest(`/api/comments/${comment.id}`, 'DELETE', {version: comment.version});
              notifyTaskWorkspace('changed');
              await loadComments();
            } catch (error) { commentStatus.textContent = error.status === 409 ? taskText('Комментарий изменился. Обновите список.', 'The comment changed. Refresh the list.') : taskText('Не удалось удалить комментарий.', 'Could not delete the comment.'); }
          }, true]] : []),
        ]) {
          const button = Object.assign(document.createElement('button'), {type: 'button', textContent: label, className: 'btn-ghost'});
          button.onclick = () => {
            if (draftPicker.uploading()) return;
            if (!deleting && !canDiscard(commentForm)) return;
            if (deleting) button.disabled = true;
            Promise.resolve(action()).finally(() => { button.disabled = false; });
            if (!deleting) commentText.focus();
          };
          actions.append(button);
        }
      }
      commentItems.append(item);
    }
    nextComment = data.next_cursor;
    commentMore.hidden = nextComment === null;
    commentStatus.textContent = !commentItems.children.length ? taskText('Комментариев пока нет.', 'No comments yet.') : '';
    const ids = data.comments.filter(comment => comment.unread).map(comment => comment.id);
    const unread = ids.length && document.visibilityState === 'visible'
      ? (await taskRequest(`${commentPath}/comments/read`, 'POST', {ids})).unread : data.unread;
    if (seq === commentRequest) commentsPanel.querySelector('[data-unread]').textContent = unread ? `(${unread} ${taskText('новых', 'unread')})` : '';
  } catch (error) {
    if (seq === commentRequest) commentStatus.textContent = error.status === 401 ? taskText('Войдите, чтобы открыть комментарии.', 'Sign in to view comments.') : taskText('Не удалось загрузить комментарии. Нажмите «Обновить».', 'Could not load comments. Select “Refresh” to retry.');
  } finally {
    if (seq === commentRequest) commentMore.disabled = false;
  }
}

commentsPanel.addEventListener('toggle', async () => {
  if (!commentsPanel.open) return;
  loadComments();
  try {
    const result = await taskRequest(`${commentPath}/subscription`);
    subscription.dataset.subscribed = String(result.subscribed);
    subscription.textContent = result.subscribed ? taskText('Отписаться', 'Unsubscribe') : taskText('Подписаться', 'Subscribe');
    subscription.hidden = false;
  } catch { subscription.hidden = true; }
});
window.addEventListener('focus', () => { if (commentsPanel.open && !commentSend.disabled) loadComments(); });
commentsPanel.querySelector('[data-refresh]').onclick = () => loadComments();
commentMore.onclick = () => loadComments(nextComment);
commentCancel.onclick = () => { if (!draftPicker.uploading() && canDiscard(commentForm)) resetComment(); };
subscription.onclick = async () => {
  subscription.disabled = true;
  try {
    const result = await taskRequest(`${commentPath}/subscription`, 'PUT', {subscribed: subscription.dataset.subscribed !== 'true'});
    subscription.dataset.subscribed = String(result.subscribed);
    subscription.textContent = result.subscribed ? taskText('Отписаться', 'Unsubscribe') : taskText('Подписаться', 'Subscribe');
  } catch { commentStatus.textContent = taskText('Не удалось изменить подписку.', 'Could not update the subscription.'); }
  finally { subscription.disabled = false; }
};

commentText.addEventListener('input', async () => {
  const seq = ++mentionRequest;
        mentionOptions.hidden = true;
        mentionStatus.textContent = '';
  const cursor = commentText.selectionStart;
  const fragment = commentText.value.slice(0, cursor).match(/(?:^|\s)@([^@\n]{0,60})$/u);
  if (!fragment) return;
  await new Promise(resolve => setTimeout(resolve, 150));
  if (seq !== mentionRequest) return;
  try {
    const {people} = await taskRequest(`${commentPath}/mention-candidates?q=${encodeURIComponent(fragment[1])}`);
    if (seq !== mentionRequest || cursor !== commentText.selectionStart) return;
    mentionOptions.replaceChildren(...people.map(person => {
      const button = Object.assign(document.createElement('button'), {type: 'button', className: 'btn-ghost',
        textContent: `${person.name}${person.username ? ` · @${person.username}` : ''} · #${person.id}`});
      button.onclick = () => {
        if (!selectedMentions.some(entry => entry.id === person.id)) selectedMentions.push(person);
        commentText.setRangeText(`@${person.name} `, cursor - fragment[1].length - 1, cursor, 'end');
         mentionOptions.hidden = true;
         mentionStatus.textContent = '';
        renderMentions();
        commentText.focus();
      };
      return button;
    }));
    mentionOptions.hidden = !people.length;
    mentionStatus.textContent = people.length ? taskText(`Вариантов: ${people.length}. Нажмите стрелку вниз или Tab.`, `${people.length} suggestions. Press Down or Tab.`) : taskText('Совпадений нет.', 'No matches.');
  } catch { mentionOptions.hidden = true; }
});

commentForm.addEventListener('keydown', event => {
  if (mentionOptions.hidden || (event.target !== commentText && !mentionOptions.contains(event.target))) return;
  if (event.key === 'Escape') {
    event.preventDefault();
    mentionOptions.hidden = true;
    mentionStatus.textContent = '';
    commentText.focus();
  } else if (event.key === 'Enter' && mentionOptions.contains(event.target)) {
    event.preventDefault();
    event.target.click();
  } else if (event.key === 'ArrowDown' || event.key === 'ArrowUp') {
    event.preventDefault();
    const options = [...mentionOptions.querySelectorAll('button')];
    const index = options.indexOf(event.target);
    const next = event.key === 'ArrowDown' ? (index + 1) % options.length : (index > 0 ? index - 1 : options.length - 1);
    options[next].focus();
  }
});

commentForm.addEventListener('submit', async event => {
  event.preventDefault();
  if (commentSend.disabled) return;
  commentError.textContent = '';
  if (draftPicker.pending()) { commentError.textContent = taskText('Завершите загрузку или уберите выбранные файлы и ссылки.', 'Finish uploading or clear the selected files and links.'); return; }
  const body = {body: commentText.value, mentions: selectedMentions.map(person => person.id), attachment_ids: draftPicker.ids()};
  if (!body.body.trim() && !body.attachment_ids.length && !editingComment?.attachments.length) {
    commentError.textContent = taskText('Введите текст или прикрепите вложение.', 'Write a comment or add an attachment.'); return;
  }
  if (editingComment) body.version = editingComment.version;
  if (replyTo) body.parent_id = replyTo.id;
  setFormBusy(commentForm, commentSend, true);
  try {
    if (renewCommentSession && !await refreshFormSession()) { showReauth(commentError); return; }
    renewCommentSession = false;
    await taskRequest(editingComment ? `/api/comments/${editingComment.id}` : `${commentPath}/comments`,
      editingComment ? 'PATCH' : 'POST', body, editingComment ? null : commentKey);
    notifyTaskWorkspace('changed');
    draftPicker.publish();
    setFormBusy(commentForm, commentSend, false);
    resetComment();
    await loadComments();
  } catch (error) {
    if (error.status === 401 || error.message === 'Invalid CSRF token') {
      renewCommentSession = true;
      showReauth(commentError);
    } else commentError.textContent = error.status === 409 ? taskText('Конфликт. Черновик не потерян; скопируйте текст и откройте актуальный комментарий.', 'The comment changed. Copy your draft and reopen the latest comment.')
      : error.status === 400 ? taskText('Проверьте текст, получателей упоминаний и исходный комментарий.', 'Check the text, mentions and comment you are replying to.') : taskText('Не удалось сохранить. Повторите попытку.', 'Could not save. Try again.');
  } finally { setFormBusy(commentForm, commentSend, false); }
});

resetComment();
const requestedSection = location.hash.slice(1) || new URLSearchParams(location.search).get('section');
if (requestedSection === 'comments') commentsPanel.open = true;

const attachmentPanel = document.querySelector('#attachments');
const attachmentList = attachmentPanel.querySelector('ul');
const attachmentStatus = attachmentPanel.querySelector('[role="status"]');
const taskPicker = attachmentPanel.querySelector('[data-picker]');
let attachmentRequest = 0;
async function loadAttachments() {
  const seq = ++attachmentRequest;
  try {
    const {attachments} = await taskRequest(`${commentPath}/attachments`);
    if (seq !== attachmentRequest) return;
    renderAttachments(attachmentList, attachments, loadAttachments);
    attachmentStatus.textContent = attachments.length ? '' : taskText('Вложений пока нет.', 'No attachments yet.');
  } catch {
    if (seq === attachmentRequest) attachmentStatus.textContent = taskText('Не удалось загрузить вложения. Нажмите «Обновить».', 'Could not load attachments. Select “Refresh” to retry.');
  }
}
attachmentPanel.addEventListener('toggle', () => { if (attachmentPanel.open) loadAttachments(); });
attachmentPanel.querySelector('[data-refresh]').onclick = loadAttachments;
if (taskPicker) setupAttachmentPicker(taskPicker, false, loadAttachments);
if (requestedSection === 'attachments') attachmentPanel.open = true;

function renderAttachments(list, attachments, refresh) {
  const labels = {ready: taskText('Готово', 'Ready'), pending_scan: taskText('В карантине · ожидает проверки', 'Quarantined · awaiting scan'), rejected: taskText('Не прошло проверку', 'Failed the scan')};
  list.replaceChildren(...attachments.map(item => {
    const entry = document.createElement('li');
    const path = `/api/attachments/${item.id}`;
    const metadata = `${item.original_filename} · ${item.author} · ${new Date(item.created_at).toLocaleDateString('ru-RU')}` +
      (item.size_bytes ? ` · ${Math.ceil(item.size_bytes / 1024)} ${taskText('КиБ', 'KiB')} · ${item.mime}` : ' · HTTPS');
    entry.append(document.createTextNode(`${metadata} · ${labels[item.status]} `));
    if (item.status === 'ready') {
      const link = Object.assign(document.createElement('a'), {className: 'btn-ghost',
        href: item.kind === 'link' ? item.url : `${path}/download`, textContent: item.kind === 'link' ? taskText('Открыть', 'Open') : taskText('Скачать', 'Download')});
      if (item.kind === 'link') { link.target = '_blank'; link.rel = 'noopener noreferrer'; }
      entry.append(link);
      if (['image/png', 'image/jpeg', 'image/webp'].includes(item.mime)) {
        const preview = document.createElement('details');
        preview.append(Object.assign(document.createElement('summary'), {textContent: taskText('Просмотр изображения', 'Preview image')}));
        preview.addEventListener('toggle', () => {
          if (preview.open && !preview.querySelector('img')) {
            preview.append(Object.assign(document.createElement('img'), {src: `${path}/preview`, alt: item.original_filename}));
          }
        });
        entry.append(preview);
      }
    }
    if (item.can_remove) {
      const remove = Object.assign(document.createElement('button'), {type: 'button', className: 'btn-ghost', textContent: taskText('Удалить', 'Delete')});
      remove.onclick = async () => {
        if (!window.confirm(taskText('Удалить вложение?', 'Delete this attachment?'))) return;
        remove.disabled = true;
        try { await taskRequest(path, 'DELETE'); await refresh(); }
        catch { remove.textContent = taskText('Повторить удаление', 'Retry deletion'); }
        finally { remove.disabled = false; }
      };
      entry.append(remove);
    }
    return entry;
  }));
}

function setupAttachmentPicker(panel, draft, refresh) {
  const input = panel.querySelector('input[type="file"]');
  const drop = input.closest('label');
  const fileNames = panel.querySelector('[data-file-names]');
  const start = panel.querySelector('[data-upload]');
  const clear = panel.querySelector('[data-clear-files]');
  const cancel = panel.querySelector('[data-upload-cancel]');
  const progress = panel.querySelector('progress');
  const links = panel.querySelector('textarea');
  const addLinks = panel.querySelector('[data-add-links]');
  const status = panel.querySelector('[role="status"]');
  const staged = panel.querySelector('[data-staged]');
  let files = [], entries = [], xhr, running = false, fileKey, linkKey;
  if (!draft) watchForm(panel, () => JSON.stringify([fileKey, links.value]));
  const busy = () => running || Boolean(panel.closest('form')?.querySelector('button[type="submit"]').disabled);
  const paint = () => {
    fileNames.textContent = files.map(file => file.name).join(' · ');
    start.disabled = running || !files.length;
    clear.hidden = running || !files.length;
    addLinks.disabled = running;
    input.disabled = running;
    links.disabled = running;
    cancel.hidden = !xhr;
    progress.hidden = !xhr;
    staged.replaceChildren(...entries.map(entry => {
      const row = document.createElement('li');
      const remove = Object.assign(document.createElement('button'), {type: 'button', textContent: '×', className: 'btn-ghost', ariaLabel: `${taskText('Убрать', 'Remove')} ${entry.name}`});
      remove.onclick = () => {
        if (busy()) return;
        entries = entries.filter(item => item.id !== entry.id);
        taskRequest(`/api/attachments/${entry.id}?draft=1`, 'DELETE').catch(() => {});
        paint();
      };
      row.append(document.createTextNode(`${entry.name} `), remove);
      return row;
    }));
  };
  const choose = selection => {
    if (busy()) return;
    if (selection.length + entries.length > 10 || selection.some(file => !file.size || file.size > 20 * 1024 * 1024)) {
      input.value = '';
      status.textContent = taskText('До 10 вложений за операцию, до 20 МиБ на файл.', 'Up to 10 attachments at a time, 20 MiB per file.');
      return;
    }
    files = selection;
    fileKey = files.length ? crypto.randomUUID() : undefined;
    status.textContent = '';
    start.textContent = taskText('Загрузить файлы', 'Upload files');
    paint();
  };
  input.onchange = () => choose([...input.files]);
  drop.ondragover = event => { event.preventDefault(); if (!busy()) drop.dataset.drag = ''; };
  drop.ondragleave = () => { delete drop.dataset.drag; };
  drop.ondrop = event => { event.preventDefault(); delete drop.dataset.drag; choose([...event.dataTransfer.files]); };
  clear.onclick = () => { input.value = ''; choose([]); };
  links.oninput = () => { linkKey = undefined; };
  cancel.onclick = () => xhr?.abort();
  start.onclick = () => {
    if (busy() || !files.length || files.length + entries.length > 10) return;
    const body = new FormData();
    body.append('draft', draft ? '1' : '0');
    files.forEach(file => body.append('files', file));
    xhr = new XMLHttpRequest();
    xhr.open('POST', `${commentPath}/attachments`);
    xhr.setRequestHeader('X-CSRF-Token', taskCsrf.content);
    xhr.setRequestHeader('Idempotency-Key', fileKey);
    xhr.responseType = 'json';
    xhr.timeout = 180000;
    progress.value = 0;
    xhr.upload.onprogress = event => {
      if (event.lengthComputable) progress.value = Math.round(event.loaded * 100 / event.total);
      if (progress.value === 100) status.textContent = taskText('Проверяем формат и сохраняем…', 'Checking file format and saving…');
    };
    const failure = message => { status.textContent = message; start.textContent = taskText('Повторить загрузку', 'Retry upload'); };
    xhr.onload = () => {
      if (xhr.status !== 201) {
        failure(xhr.status === 429 ? taskText('Загрузка занята. Повторите попытку.', 'Uploads are busy. Try again.') : taskText(xhr.response?.error || 'Не удалось загрузить файлы.', 'Could not upload the files. Check the file types and sizes.'));
        return;
      }
      if (draft) entries.push(...xhr.response.ids.map((id, index) => ({id, name: files[index].name})));
      files = []; fileKey = undefined; input.value = '';
      start.textContent = taskText('Загрузить файлы', 'Upload files');
      status.textContent = draft ? taskText('Файлы будут прикреплены при отправке.', 'Files will be attached when you send the comment.') : taskText('Файлы в карантине до проверки.', 'Files are quarantined until scanned.');
      refresh();
    };
    xhr.onabort = () => failure(taskText('Загрузка отменена. Можно повторить.', 'Upload canceled. You can try again.'));
    xhr.onerror = xhr.ontimeout = () => failure(taskText('Нет ответа. Повторите загрузку.', 'No response. Retry the upload.'));
    xhr.onloadend = () => { xhr = null; running = false; paint(); };
    running = true;
    status.textContent = taskText('Загрузка…', 'Uploading…');
    paint();
    xhr.send(body);
  };
  addLinks.onclick = async () => {
    const values = links.value.split('\n').map(line => line.trim()).filter(Boolean);
    if (busy() || !values.length) return;
    if (values.length + entries.length > 10) { status.textContent = taskText('До 10 вложений за операцию.', 'Up to 10 attachments at a time.'); return; }
    running = true; paint();
    try {
      const {ids} = await taskRequest(`${commentPath}/attachments`, 'POST', {links: values, draft}, linkKey ||= crypto.randomUUID());
      if (draft) entries.push(...ids.map((id, index) => ({id, name: new URL(values[index]).hostname})));
      links.value = ''; linkKey = undefined;
      status.textContent = draft ? taskText('Ссылки будут прикреплены при отправке.', 'Links will be attached when you send the comment.') : taskText('Ссылки прикреплены.', 'Links attached.');
      refresh();
    } catch (error) { status.textContent = taskText(error.message || 'Не удалось прикрепить ссылки.', 'Could not attach the links. Check that they use approved HTTPS domains.'); }
    finally { running = false; paint(); }
  };
  return {
    ids: () => entries.map(item => item.id),
    uploading: () => running,
    pending: () => running || files.length || links.value.trim(),
    snapshot: () => [fileKey, links.value, entries.map(item => item.id)],
    publish: () => { entries = []; },
    reset: () => {
      xhr?.abort();
      for (const entry of entries) taskRequest(`/api/attachments/${entry.id}?draft=1`, 'DELETE').catch(() => {});
      entries = []; files = []; fileKey = undefined; linkKey = undefined; input.value = ''; links.value = ''; status.textContent = ''; paint();
    },
  };
}

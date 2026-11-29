const taskCsrf = document.querySelector('meta[name="csrf-token"]');
const taskActor = Number(document.querySelector('meta[name="actor-id"]').content);

async function taskRequest(url, method = 'GET', body, key) {
  const response = await fetch(url, {method, headers: {
    'X-CSRF-Token': taskCsrf.content, ...(body && {'Content-Type': 'application/json'}), ...(key && {'Idempotency-Key': key}),
  }, body: body ? JSON.stringify(body) : undefined});
  const data = await response.json().catch(() => ({}));
  if (!response.ok) throw Object.assign(new Error(data.error || 'Запрос не выполнен.'), {status: response.status});
  return data;
}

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

function resetComment(reply, original) {
  replyTo = reply;
  editingComment = original;
  commentText.value = original?.body ?? '';
  selectedMentions = original?.mentions ?? [];
  commentTarget.textContent = original ? `Редактирование #${original.id}` : reply ? `Ответ на комментарий #${reply.id} · ${reply.author}` : '';
  commentSend.textContent = original ? 'Сохранить' : 'Отправить';
  commentCancel.hidden = !original && !reply;
  commentError.textContent = '';
  commentKey = crypto.randomUUID();
  mentionOptions.hidden = true;
  renderMentions();
  watchForm(commentForm, commentSnapshot);
}

function commentSnapshot() {
  return JSON.stringify([commentText.value, selectedMentions.map(person => person.id)]);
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
  commentStatus.textContent = 'Загрузка…';
  try {
    const data = await taskRequest(`${commentPath}/comments${cursor ? `?cursor=${cursor}` : ''}`);
    if (seq !== commentRequest || !commentsPanel.open) return;
    canComment = Boolean(data.can_comment);
    if (canComment) commentForm.hidden = false;
    else if (!isDirty(commentForm)) commentForm.hidden = true;
    if (!cursor) commentItems.replaceChildren();
    for (const comment of data.comments) {
      const item = document.createElement('li');
      const heading = document.createElement('strong');
      const time = new Date(comment.created_at).toLocaleString('ru-RU');
      heading.textContent = `${comment.parent_id ? `↳ #${comment.parent_id} · ` : ''}${comment.author} · ${time}${comment.edited_at ? ' · изменён' : ''}${comment.unread ? ' · новый' : ''}`;
      const text = Object.assign(document.createElement('p'), {textContent: comment.body ?? 'Комментарий удалён.'});
      item.append(heading, text);
      if (comment.mentions.length) item.append(Object.assign(document.createElement('span'), {textContent: comment.mentions.map(person => `@${person.name}`).join(' · ')}));
      const actions = document.createElement('div');
      item.append(actions);
      if (canComment && !comment.deleted_at) {
        for (const [label, action] of [
          ...(!comment.parent_id ? [['Ответить', () => resetComment(comment)]] : []),
          ...(comment.author_id === taskActor ? [['Изменить', () => resetComment(null, comment)], ['Удалить', async () => {
            if (!window.confirm('Удалить комментарий? Ответы останутся.')) return;
            try {
              await taskRequest(`/api/comments/${comment.id}`, 'DELETE', {version: comment.version});
              await loadComments();
            } catch (error) { commentStatus.textContent = error.status === 409 ? 'Комментарий изменился. Обновите список.' : 'Не удалось удалить комментарий.'; }
          }]] : []),
        ]) {
          const button = Object.assign(document.createElement('button'), {type: 'button', textContent: label, className: 'btn-ghost'});
          button.onclick = () => {
            if (label !== 'Удалить' && !canDiscard(commentForm)) return;
            if (label === 'Удалить') button.disabled = true;
            Promise.resolve(action()).finally(() => { button.disabled = false; });
            if (label !== 'Удалить') commentText.focus();
          };
          actions.append(button);
        }
      }
      commentItems.append(item);
    }
    nextComment = data.next_cursor;
    commentMore.hidden = nextComment === null;
    commentStatus.textContent = !commentItems.children.length ? 'Комментариев пока нет.' : '';
    const ids = data.comments.filter(comment => comment.unread).map(comment => comment.id);
    const unread = ids.length && document.visibilityState === 'visible'
      ? (await taskRequest(`${commentPath}/comments/read`, 'POST', {ids})).unread : data.unread;
    if (seq === commentRequest) commentsPanel.querySelector('[data-unread]').textContent = unread ? `(${unread} новых)` : '';
  } catch (error) {
    if (seq === commentRequest) commentStatus.textContent = error.status === 401 ? 'Войдите, чтобы открыть комментарии.' : 'Не удалось загрузить комментарии. Нажмите «Обновить».';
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
    subscription.textContent = result.subscribed ? 'Отписаться' : 'Подписаться';
    subscription.hidden = false;
  } catch { subscription.hidden = true; }
});
window.addEventListener('focus', () => { if (commentsPanel.open && !commentSend.disabled) loadComments(); });
commentsPanel.querySelector('[data-refresh]').onclick = () => loadComments();
commentMore.onclick = () => loadComments(nextComment);
commentCancel.onclick = () => { if (canDiscard(commentForm)) resetComment(); };
subscription.onclick = async () => {
  subscription.disabled = true;
  try {
    const result = await taskRequest(`${commentPath}/subscription`, 'PUT', {subscribed: subscription.dataset.subscribed !== 'true'});
    subscription.dataset.subscribed = String(result.subscribed);
    subscription.textContent = result.subscribed ? 'Отписаться' : 'Подписаться';
  } catch { commentStatus.textContent = 'Не удалось изменить подписку.'; }
  finally { subscription.disabled = false; }
};

commentText.addEventListener('input', async () => {
  const seq = ++mentionRequest;
  mentionOptions.hidden = true;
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
        renderMentions();
        commentText.focus();
      };
      return button;
    }));
    mentionOptions.hidden = !people.length;
  } catch { mentionOptions.hidden = true; }
});

commentForm.addEventListener('submit', async event => {
  event.preventDefault();
  if (commentSend.disabled) return;
  commentError.textContent = '';
  const body = {body: commentText.value, mentions: selectedMentions.map(person => person.id)};
  if (!body.body.trim()) { commentError.textContent = 'Введите текст комментария.'; return; }
  if (editingComment) body.version = editingComment.version;
  if (replyTo) body.parent_id = replyTo.id;
  setFormBusy(commentForm, commentSend, true);
  try {
    if (renewCommentSession && !await refreshFormSession()) { showReauth(commentError); return; }
    renewCommentSession = false;
    await taskRequest(editingComment ? `/api/comments/${editingComment.id}` : `${commentPath}/comments`,
      editingComment ? 'PATCH' : 'POST', body, editingComment ? null : commentKey);
    setFormBusy(commentForm, commentSend, false);
    resetComment();
    await loadComments();
  } catch (error) {
    if (error.status === 401 || error.message === 'Invalid CSRF token') {
      renewCommentSession = true;
      showReauth(commentError);
    } else commentError.textContent = error.status === 409 ? 'Конфликт. Черновик не потерян; скопируйте текст и откройте актуальный комментарий.'
      : error.status === 400 ? 'Проверьте текст, получателей упоминаний и исходный комментарий.' : 'Не удалось сохранить. Повторите попытку.';
  } finally { setFormBusy(commentForm, commentSend, false); }
});

resetComment();
if (location.hash === '#comments') commentsPanel.open = true;

{
  const rail = document.querySelector('#sidebar');
  const showMenu = document.querySelector('#sidebar-open');
  const hideMenu = document.querySelector('#sidebar-collapse');
  const profile = document.querySelector('#profile-menu');
  const workArea = document.querySelector('.work-area');
  const phone = matchMedia('(max-width: 900px)');
  const actor = document.querySelector('meta[name=actor-id]').content;
  const storageKey = `workspace:${actor}`;
  let settings = {};
  try { settings = JSON.parse(localStorage.getItem(storageKey)) || {}; } catch {}

  document.querySelector('.skip-link').addEventListener('click', event => {
    const main = document.querySelector('#workspace-content');
    if (!main) return;
    event.preventDefault();
    main.focus({preventScroll: true});
    main.scrollIntoView({block: 'start'});
  });

  const firstBoard = document.querySelector('[data-first-board]');
  if (firstBoard) {
    const button = firstBoard.querySelector('button');
    const status = firstBoard.querySelector('[role=status]');
    let reauth = false;
    watchForm(firstBoard);
    if (new URL(location.href).searchParams.get('board_action') === 'new') firstBoard.elements.name.focus();
    firstBoard.onsubmit = async event => {
      event.preventDefault();
      if (button.disabled) return;
      const payload = Object.fromEntries(new FormData(firstBoard));
      if (!payload.name.trim()) { firstBoard.elements.name.focus(); return; }
      setFormBusy(firstBoard, button, true);
      status.textContent = '';
      try {
        if (reauth && !await refreshFormSession()) { showReauth(status); return; }
        const board = await taskRequest('/api/boards', 'POST', payload);
        formBaselines.delete(firstBoard);
        location.replace(`/?board_id=${board.id}`);
      } catch (error) {
        reauth = error.status === 401 || error.message === 'Invalid CSRF token';
        if (reauth) showReauth(status);
        else status.textContent = error.message;
      } finally { setFormBusy(firstBoard, button, false); }
    };
  }

  const branches = [...rail.querySelectorAll('[data-branch]')];
  for (const branch of branches) {
    const key = branch.dataset.branch;
    if (typeof settings[key] === 'boolean' && !branch.querySelector('[aria-current=page]')) branch.open = settings[key];
  }
  const save = () => {
    try { localStorage.setItem(storageKey, JSON.stringify(settings)); } catch {}
  };
  for (const branch of branches) branch.addEventListener('toggle', () => {
    if (branch.open === settings[branch.dataset.branch]) return;
    settings[branch.dataset.branch] = branch.open;
    save();
  });

  const setMenu = (open, moveFocus = false) => {
    rail.classList.toggle('collapsed', phone.matches && !open);
    rail.classList.toggle('compact', !phone.matches && !open);
    rail.inert = phone.matches && !open;
    if (rail.inert) profile.open = false;
    workArea.inert = document.body.classList.contains('workspace-full') || phone.matches && open;
    showMenu.setAttribute('aria-expanded', String(open));
    hideMenu.setAttribute('aria-expanded', String(open));
    if (!phone.matches) {
      settings.compact = !open;
      save();
    }
    if (moveFocus) (open ? hideMenu : showMenu).focus({preventScroll: true});
  };
  setMenu(!phone.matches && settings.compact !== true);
  phone.addEventListener('change', () => setMenu(!phone.matches && settings.compact !== true, rail.contains(document.activeElement)));
  showMenu.onclick = () => setMenu(showMenu.getAttribute('aria-expanded') !== 'true', true);
  hideMenu.onclick = () => setMenu(false, true);
  document.querySelector('#sidebar-backdrop').onclick = () => setMenu(false, true);
  const profileButton = document.querySelector('[data-toggle-profile]');
  profile.addEventListener('toggle', () => profileButton.setAttribute('aria-expanded', String(profile.open && !rail.inert)));
  profileButton.onclick = () => {
    if (rail.inert) setMenu(true);
    profile.open = !profile.open;
    profile.querySelector('summary').focus({preventScroll: true});
  };
  document.addEventListener('error', event => {
    if (event.target instanceof HTMLImageElement && event.target.parentElement?.classList.contains('avatar')) event.target.hidden = true;
  }, true);
  for (const image of document.querySelectorAll('.avatar img')) {
    if (image.complete && !image.naturalWidth) image.hidden = true;
  }
  rail.addEventListener('click', event => {
    if (phone.matches && event.target.closest('[data-create-task], #btn-add-board, .board-nav-edit, [data-board-access]')) {
      if (!event.metaKey && !event.ctrlKey && !event.altKey && !event.shiftKey) setMenu(false, true);
    }
  }, true);

  const searchForm = document.querySelector('#workspace-search');
  const input = searchForm.elements.q;
  const suggestions = searchForm.querySelector('.search-popover');
  const status = searchForm.querySelector('[role=status]');
  const resultsList = document.querySelector('#workspace-search-results');
  const groups = [...resultsList.querySelectorAll('[data-search-group]')];
  let pending, requestController, active;
  const selectResult = option => {
    active?.setAttribute('aria-selected', 'false');
    active = option;
    if (active) {
      active.setAttribute('aria-selected', 'true');
      input.setAttribute('aria-activedescendant', active.id);
      active.scrollIntoView({block: 'nearest'});
    } else input.removeAttribute('aria-activedescendant');
  };
  const closeSearch = () => {
    if (suggestions.hidden) return;
    clearTimeout(pending);
    requestController?.abort();
    selectResult(null);
    suggestions.hidden = true;
    input.setAttribute('aria-expanded', 'false');
  };
  const search = () => {
    const q = input.value.trim();
    if (!q) { closeSearch(); return; }
    clearTimeout(pending);
    requestController?.abort();
    selectResult(null);
    for (const group of groups) group.hidden = true;
    suggestions.hidden = false;
    input.setAttribute('aria-expanded', 'true');
    status.textContent = searchForm.dataset.loading;
    pending = setTimeout(async () => {
      const controller = new AbortController();
      requestController = controller;
      const params = new URLSearchParams({q, board_id: searchForm.dataset.board});
      try {
        const response = await fetch(`/api/workspace/search?${params}`, {signal: controller.signal});
        if (controller.signal.aborted) return;
        if (response.status === 401) { status.textContent = searchForm.dataset.session; return; }
        if (!response.ok) throw new Error(response.status);
        const results = await response.json();
        if (controller.signal.aborted) return;
        for (const group of groups) {
          const items = results[group.dataset.searchGroup];
          group.querySelector('ul').replaceChildren(...items.map((item, index) => {
            const row = document.createElement('li');
            const link = document.createElement('a');
            row.setAttribute('role', 'presentation');
            link.href = item.url;
            link.id = `search-${group.dataset.searchGroup}-${index}`;
            link.tabIndex = -1;
            link.setAttribute('role', 'option');
            link.setAttribute('aria-selected', 'false');
            if (item.detail) {
              const reference = document.createElement('small');
              reference.textContent = item.detail;
              link.append(reference);
            }
            link.append(item.label);
            row.append(link);
            return row;
          }));
          group.hidden = items.length === 0;
        }
        status.textContent = groups.every(group => group.hidden) ? searchForm.dataset.empty : '';
        resultsList.scrollTop = 0;
      } catch {
        if (!controller.signal.aborted) status.textContent = searchForm.dataset.error;
      }
    }, 200);
  };
  const focusSearch = () => {
    if (document.body.classList.contains('workspace-full') || document.querySelector('dialog[open], .modal-backdrop[style*="display: flex"]')) return;
    if (phone.matches && !rail.inert) setMenu(false);
    input.focus({preventScroll: true});
    input.select();
    if (suggestions.hidden) search();
  };
  for (const button of document.querySelectorAll('[data-open-search]')) button.onclick = focusSearch;
  input.addEventListener('input', search);
  searchForm.addEventListener('click', event => {
    if (event.target.closest('.search-field') && suggestions.hidden) search();
    if (event.target.closest('a') && !event.ctrlKey && !event.metaKey && !event.shiftKey && !event.altKey) closeSearch();
  });
  for (const type of ['pointerdown', 'focusin']) document.addEventListener(type, event => {
    if (!searchForm.contains(event.target)) closeSearch();
  });
  searchForm.addEventListener('keydown', event => {
    if (event.isComposing) return;
    if (event.key === 'Escape' && !suggestions.hidden) {
      event.preventDefault();
      closeSearch();
      input.focus();
      return;
    }
    if (event.target !== input || event.ctrlKey || event.metaKey || event.altKey || event.shiftKey) return;
    if (event.key === 'Enter' && active) {
      event.preventDefault();
      active.click();
    } else if (['ArrowDown', 'ArrowUp'].includes(event.key) && input.value.trim()) {
      event.preventDefault();
      if (suggestions.hidden) { search(); return; }
      const links = [...resultsList.querySelectorAll('[data-search-group]:not([hidden]) a')];
      const index = links.indexOf(active);
      selectResult(event.key === 'ArrowDown' ? links[Math.min(index + 1, links.length - 1)] : links[index < 0 ? links.length - 1 : index - 1]);
    }
  });
  document.addEventListener('keydown', event => {
    if ((event.ctrlKey || event.metaKey) && !event.altKey && event.key.toLowerCase() === 'k') {
      event.preventDefault();
      focusSearch();
    } else if (event.key === 'Escape' && !event.defaultPrevented && !document.querySelector('dialog[open], .modal-backdrop[style*="display: flex"]')) {
      const popup = rail.querySelector('.nav-board-menu[open], .profile-menu[open]');
      if (popup) { popup.open = false; popup.querySelector('summary').focus(); event.preventDefault(); }
      else if (phone.matches && !rail.inert) { setMenu(false, true); event.preventDefault(); }
    }
  });
}

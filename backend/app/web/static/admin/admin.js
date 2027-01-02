/* Admin panel: vanilla JavaScript, the same protected admin API as every other client. */
(function () {
  'use strict';
  var REALM = 'admin';
  var API = '/api/v1';
  var token = null;
  var me = null;
  var refreshTimer = null;

  function $(s, root) { return (root || document).querySelector(s); }
  function $$(s, root) { return Array.prototype.slice.call((root || document).querySelectorAll(s)); }
  function esc(v) { return String(v == null ? '' : v).replace(/[&<>"']/g, function (c) { return ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' })[c]; }); }
  function toast(msg, kind) { var t = $('#toast'); if (!t) return; t.textContent = msg; t.className = 'toast ' + (kind || ''); clearTimeout(t._h); t._h = setTimeout(function () { t.classList.add('hidden'); }, 4200); }

  async function refreshAccess() {
    try {
      var r = await fetch(API + '/auth/' + REALM + '/refresh', { method: 'POST', credentials: 'same-origin' });
      if (!r.ok) return false;
      var d = await r.json();
      token = d.access_token; me = d.user;
      scheduleRefresh(d.expires_in);
      return true;
    } catch (e) { return false; }
  }
  function scheduleRefresh(sec) {
    clearTimeout(refreshTimer);
    refreshTimer = setTimeout(refreshAccess, Math.max(10, (sec || 600) - 45) * 1000);
  }

  async function api(method, path, body, opts) {
    opts = opts || {};
    var headers = {};
    if (token) headers['Authorization'] = 'Bearer ' + token;
    if (body !== undefined && body !== null) headers['Content-Type'] = 'application/json';
    if (opts.headers) Object.keys(opts.headers).forEach(function (k) { headers[k] = opts.headers[k]; });
    var r = await fetch(API + path, { method: method, headers: headers, credentials: 'same-origin', body: body !== undefined && body !== null ? JSON.stringify(body) : undefined });
    if (r.status === 401 && !opts.noRetry) {
      var ok = await refreshAccess();
      if (ok) return api(method, path, body, { headers: opts.headers, noRetry: true });
      location.href = '/admin/login';
      throw new Error('Требуется повторный вход');
    }
    var data = null;
    try { data = await r.json(); } catch (e) { data = null; }
    if (!r.ok) {
      var err = data && data.error ? data.error : { message: 'Ошибка ' + r.status, details: [] };
      var ex = new Error(err.message || ('Ошибка ' + r.status)); ex.code = err.code; ex.details = err.details || []; ex.status = r.status;
      throw ex;
    }
    return data;
  }

  function showErr(el, e) {
    var lines = [esc(e.message || String(e))];
    if (e.details && e.details.length) {
      lines.push('<ul>' + e.details.map(function (d) {
        var loc = d.loc ? (Array.isArray(d.loc) ? d.loc.join('.') + ': ' : d.loc + ': ') : '';
        return '<li>' + esc(loc + (d.msg || JSON.stringify(d))) + '</li>';
      }).join('') + '</ul>');
    }
    el.innerHTML = lines.join(''); el.classList.remove('hidden');
  }
  function hideErr(el) { el.classList.add('hidden'); el.innerHTML = ''; }

  // ---------- Tabs ----------
  $$('#tabs button').forEach(function (b) {
    b.addEventListener('click', function () {
      $$('#tabs button').forEach(function (x) { x.classList.toggle('active', x === b); });
      $$('main .tab').forEach(function (t) { t.classList.toggle('active', t.id === 'tab-' + b.dataset.tab); });
      if (b.dataset.tab === 'users') loadUsers();
      if (b.dataset.tab === 'schedule') loadSchedule();
      if (b.dataset.tab === 'houses') loadHouses();
      if (b.dataset.tab === 'people') loadPeople();
      if (b.dataset.tab === 'rules') loadRules();
      if (b.dataset.tab === 'deliveries') loadDeliveries();
      if (b.dataset.tab === 'sources') loadSources();
      if (b.dataset.tab === 'shifts') loadShifts();
      if (b.dataset.tab === 'infra') loadInfra();
      if (b.dataset.tab === 'audit') loadAudit();
    });
  });

  // ---------- Confirm modal ----------
  var confirmCb = null;
  window.__confirm = function (title, text, cb) { $('#confirm-title').textContent = title; $('#confirm-text').textContent = text; confirmCb = cb; $('#confirm-modal').classList.remove('hidden'); };
  $('#confirm-no').addEventListener('click', function () { $('#confirm-modal').classList.add('hidden'); confirmCb = null; });
  $('#confirm-yes').addEventListener('click', function () { var cb = confirmCb; $('#confirm-modal').classList.add('hidden'); confirmCb = null; if (cb) cb(); });

  // ---------- USERS ----------
  var usersCache = [];
  var usersHouses = [];
  var usersHousesLoaded = false;
  var usersSelected = {};
  var bulkHousesSig = null;

  async function loadAdminHouses(force) {
    if (usersHousesLoaded && !force) return usersHouses;
    try {
      var data = await api('GET', '/admin/boiler-houses?page_size=200');
      usersHouses = data.items || [];
    } catch (e) { usersHouses = usersHouses || []; }
    usersHousesLoaded = true;
    return usersHouses;
  }
  function houseById(id) {
    for (var i = 0; i < usersHouses.length; i++) if (usersHouses[i].id === id) return usersHouses[i];
    return null;
  }
  function houseTitle(h) { return h ? (h.code + ' · ' + h.name + (h.address ? ' · ' + h.address : '')) : ''; }
  function populateUsersHouseSelect() {
    var sel = $('#users-house'); if (!sel) return;
    var cur = sel.value;
    sel.innerHTML = '<option value="">Все объекты</option>' + usersHouses.filter(function (h) { return !h.is_deleted; }).map(function (h) {
      return '<option value="' + esc(h.id) + '">' + esc(h.code + ' · ' + h.name) + '</option>';
    }).join('');
    sel.value = cur;
    if (sel.value !== cur) sel.value = '';
  }
  function selectedBulkHouseIds() { return $$('#bulk-houses input:checked').map(function (c) { return c.value; }); }
  function renderBulkHouses() {
    var box = $('#bulk-houses'); if (!box) return;
    var checked = {};
    $$('#bulk-houses input:checked').forEach(function (c) { checked[c.value] = true; });
    var list = usersHouses.filter(function (h) { return !h.is_deleted; });
    var sig = list.map(function (h) { return h.id + ':' + h.code + ':' + h.name; }).join('|');
    if (sig !== bulkHousesSig) {
      bulkHousesSig = sig;
      box.innerHTML = list.map(function (h) {
        return '<label title="' + esc(houseTitle(h)) + '"><input type="checkbox" value="' + esc(h.id) + '"' + (checked[h.id] ? ' checked' : '') + '> ' + esc(h.code + ' · ' + h.name) + '</label>';
      }).join('') || '<span class="muted">Котельных пока нет</span>';
    }
    updateBulkUi();
  }
  function updateBulkUi() {
    var ids = Object.keys(usersSelected);
    var cnt = $('#users-selected-count'); if (cnt) cnt.textContent = 'Выбрано: ' + ids.length;
    var btn = $('#users-bulk-apply'); if (btn) btn.disabled = ids.length === 0;
    var hids = selectedBulkHouseIds();
    var sum = $('#bulk-houses-summary');
    if (sum) {
      if (!hids.length) sum.textContent = 'Объекты не выбраны';
      else if (hids.length === 1) { var h = houseById(hids[0]); sum.textContent = 'Объект: ' + (h ? h.code + ' · ' + h.name : hids[0]); }
      else sum.textContent = 'Выбрано объектов: ' + hids.length;
    }
    var all = $('#users-check-all');
    if (all) {
      var eligible = usersCache.filter(function (u) { return u.role !== 'ADMIN' && u.role !== 'SPECIALIST'; });
      var selN = eligible.filter(function (u) { return !!usersSelected[u.id]; }).length;
      all.disabled = eligible.length === 0;
      all.checked = eligible.length > 0 && selN === eligible.length;
      all.indeterminate = selN > 0 && selN < eligible.length;
    }
  }
  function housesCellHtml(u) {
    if (u.role === 'ADMIN') return '<span class="muted">все объекты</span>';
    if (u.role === 'SPECIALIST') return '<span class="muted">не участвует</span>';
    if (!u.house_ids || !u.house_ids.length) return '<span class="muted">не назначены</span>';
    return u.house_ids.map(function (id) {
      var h = houseById(id);
      return '<span class="chip house-chip" title="' + esc(h ? houseTitle(h) : String(id)) + '">' + esc(h ? h.code : String(id).slice(0, 8)) + '</span>';
    }).join('');
  }
  async function loadUsers() {
    hideErr($('#users-err'));
    var q = $('#users-q').value.trim();
    var house = $('#users-house').value;
    try {
      await loadAdminHouses();
      populateUsersHouseSelect();
      renderBulkHouses();
      var url = '/admin/users?page_size=200' + (q ? '&q=' + encodeURIComponent(q) : '') + (house ? '&house_id=' + encodeURIComponent(house) : '');
      var data = await api('GET', url);
      usersCache = data.items || [];
      var visible = {};
      usersCache.forEach(function (u) { visible[u.id] = true; });
      Object.keys(usersSelected).forEach(function (id) { if (!visible[id]) delete usersSelected[id]; });
      var tb = $('#users-table tbody'); tb.innerHTML = '';
      for (var i = 0; i < usersCache.length; i++) {
        var u = usersCache[i];
        var tr = document.createElement('tr');
        var noAccess = u.role === 'ADMIN' || u.role === 'SPECIALIST';
        var statusHtml = (u.is_active ? '<span class="chip ok">активен</span>' : '<span class="chip bad">отключён</span>') + (u.must_change_password ? ' <span class="chip warn" title="Требуется смена пароля при входе">смена пароля</span>' : '');
        tr.innerHTML = '<td><input type="checkbox" data-act="sel" data-uid="' + esc(u.id) + '"' + (usersSelected[u.id] ? ' checked' : '') + (noAccess ? ' disabled title="Роль не участвует в доступе к котельным"' : ' title="Отметить для массового назначения"') + '></td><td><b>' + esc(u.login) + '</b></td><td>' + esc(u.full_name) + '</td><td><span class="chip">' + esc(u.role) + '</span></td><td>' + (u.phone ? esc(u.phone) : '<span class="muted">—</span>') + '</td><td>' + (u.alarm_call_enabled ? '<span class="chip warn">обзвон · ' + esc(u.call_level || 'main') + '</span>' : '<span class="muted">—</span>') + '</td><td>' + statusHtml + '</td><td>' + housesCellHtml(u) + '</td><td><div class="rowbtns"><button class="btn sm" data-act="edit">Изменить</button><button class="btn sm ghost" data-act="reset">Сбросить пароль</button>' + (u.is_active ? '<button class="btn sm danger" data-act="deactivate">Отключить</button>' : '') + '</div></td>';
        var sel = tr.querySelector('[data-act="sel"]');
        if (sel) sel.addEventListener('change', function (u) { return function (ev) { if (ev.target.checked) usersSelected[u.id] = true; else delete usersSelected[u.id]; updateBulkUi(); }; }(u));
        tr.querySelector('[data-act="edit"]').addEventListener('click', function (u) { return function () { openUserModal(u); }; }(u));
        tr.querySelector('[data-act="reset"]').addEventListener('click', function (u) { return async function () {
          var p = prompt('Новый временный пароль для ' + u.login + ' (минимум 8 символов, потребуется смена при входе)'); if (!p) return;
          try { await api('POST', '/admin/users/' + u.id + '/reset-password', { new_password: p, must_change_password: true }); toast('Пароль сброшен, сессии отозваны, выставлена обязательная смена пароля', 'ok'); loadUsers(); } catch (e) { toast(e.message, 'bad'); }
        }; }(u));
        var db = tr.querySelector('[data-act="deactivate"]');
        if (db) db.addEventListener('click', function (u) { return function () { window.__confirm('Отключить пользователя?', 'Пользователь ' + u.login + ' потеряет доступ, его сессии будут отозваны.', async function () {
          try { await api('POST', '/admin/users/' + u.id + '/deactivate'); toast('Пользователь отключён', 'ok'); loadUsers(); } catch (e) { toast(e.message, 'bad'); }
        }); }; }(u));
        tb.appendChild(tr);
      }
      if (!usersCache.length) tb.innerHTML = '<tr><td colspan="9" class="muted">Пользователи не найдены</td></tr>';
      updateBulkUi();
    } catch (e) { showErr($('#users-err'), e); }
  }
  async function doBulkAssign(mode, ids, houseIds) {
    hideErr($('#users-err'));
    try {
      var res = await api('POST', '/admin/users/bulk-house-access', { user_ids: ids, house_ids: houseIds, mode: mode });
      var msg = 'Массовое назначение: обновлено пользователей ' + res.updated;
      if (res.skipped && res.skipped.length) msg += ', пропущено ' + res.skipped.length;
      toast(msg, 'ok');
      usersSelected = {};
      loadUsers();
    } catch (e) { showErr($('#users-err'), e); toast(e.message || 'Ошибка массового назначения', 'bad'); }
  }
  $('#users-q').addEventListener('input', function () { clearTimeout(window.__uq); window.__uq = setTimeout(loadUsers, 250); });
  $('#users-house').addEventListener('change', function () { loadUsers(); });
  $('#users-check-all').addEventListener('change', function () {
    var on = this.checked;
    usersCache.forEach(function (u) {
      if (u.role === 'ADMIN' || u.role === 'SPECIALIST') return;
      if (on) usersSelected[u.id] = true; else delete usersSelected[u.id];
      var cb = document.querySelector('#users-table tbody input[data-act="sel"][data-uid="' + u.id + '"]');
      if (cb) cb.checked = on;
    });
    updateBulkUi();
  });
  $('#bulk-houses').addEventListener('change', updateBulkUi);
  $('#bulk-mode').addEventListener('change', updateBulkUi);
  $('#users-bulk-clear').addEventListener('click', function () {
    usersSelected = {};
    $$('#users-table tbody input[data-act="sel"]').forEach(function (c) { c.checked = false; });
    updateBulkUi();
  });
  $('#users-bulk-apply').addEventListener('click', function () {
    var ids = Object.keys(usersSelected);
    if (!ids.length) { toast('Отметьте пользователей в таблице', 'bad'); return; }
    var mode = $('#bulk-mode').value;
    var houseIds = selectedBulkHouseIds();
    if (!houseIds.length) {
      if (mode !== 'replace') { toast('Отметьте объекты для назначения', 'bad'); return; }
      window.__confirm('Снять все объекты?', 'У выбранных пользователей (' + ids.length + ') будет очищен список доступных котельных.', function () { doBulkAssign(mode, ids, []); });
      return;
    }
    var names = houseIds.map(function (id) { var h = houseById(id); return h ? h.code : id.slice(0, 8); }).join(', ');
    var modeText = mode === 'add' ? 'Добавить объекты' : mode === 'remove' ? 'Убрать объекты' : 'Заменить список объектов';
    window.__confirm('Массовое назначение', 'Пользователей: ' + ids.length + '. Режим: ' + modeText + '. Объекты: ' + names + '. Применить?', function () { doBulkAssign(mode, ids, houseIds); });
  });
  $('#user-new').addEventListener('click', function () { openUserModal(null); });

  async function loadHouseChecks(selected) {
    var box = $('#u-houses'); box.innerHTML = '';
    var qEl = $('#u-houses-q'); if (qEl) qEl.value = '';
    try {
      var houses = await loadAdminHouses(true);
      var list = houses.filter(function (h) { return !h.is_deleted || (selected || []).indexOf(h.id) >= 0; });
      list.forEach(function (h) {
        var l = document.createElement('label');
        l.dataset.search = (h.code + ' ' + h.name + ' ' + (h.short_name || '') + ' ' + (h.address || '')).toLowerCase();
        var c = document.createElement('input'); c.type = 'checkbox'; c.value = h.id; c.checked = (selected || []).indexOf(h.id) >= 0;
        l.appendChild(c); l.appendChild(document.createTextNode(' ' + h.code + ' · ' + h.name + (h.is_deleted ? ' (удалена)' : '')));
        box.appendChild(l);
      });
      if (!list.length) box.innerHTML = '<span class="muted">Котельных пока нет</span>';
    } catch (e) { box.innerHTML = '<span class="muted">Не удалось загрузить котельные</span>'; }
  }
  function filterHouseChecks() {
    var q = ($('#u-houses-q').value || '').trim().toLowerCase();
    $$('#u-houses label').forEach(function (l) {
      l.classList.toggle('hidden', !!q && (l.dataset.search || '').indexOf(q) < 0);
    });
  }
  $('#u-houses-q').addEventListener('input', filterHouseChecks);
  $('#u-houses-all').addEventListener('click', function () {
    $$('#u-houses label').forEach(function (l) { if (!l.classList.contains('hidden')) { var c = l.querySelector('input'); if (c) c.checked = true; } });
  });
  $('#u-houses-none').addEventListener('click', function () {
    $$('#u-houses label').forEach(function (l) { if (!l.classList.contains('hidden')) { var c = l.querySelector('input'); if (c) c.checked = false; } });
  });
  function openUserModal(u) {
    hideErr($('#user-err'));
    $('#u-id').value = u ? u.id : '';
    $('#u-login').value = u ? u.login : ''; $('#u-login').disabled = !!u;
    var roleSel = $('#u-role');
    var currentRole = u ? u.role : 'SUPERVISOR';
    $('#u-password').value = '';
    var pwLabel = $('#u-password').parentElement;
    pwLabel.style.display = u ? 'none' : '';
    var pwInput = $('#u-password');
    if (!u) { pwInput.required = currentRole !== 'SPECIALIST'; pwInput.placeholder = currentRole === 'SPECIALIST' ? 'Необязателен для специалиста' : 'Минимум 8 символов'; }
    $('#u-fullname').value = u ? u.full_name : '';
    roleSel.value = currentRole;
    $('#u-phone').value = u && u.phone ? u.phone : '';
    $('#u-call').checked = !!(u && u.alarm_call_enabled);
    $('#u-call-level').value = u && u.call_level ? u.call_level : 'main';
    if ($('#u-has-schedule')) $('#u-has-schedule').checked = !!(u && u.has_schedule);
    if ($('#u-access-group')) $('#u-access-group').value = u && u.access_group ? u.access_group : '';
    if ($('#u-must-change')) $('#u-must-change').checked = false;
    if ($('#u-must-change-wrap')) $('#u-must-change-wrap').style.display = (u || currentRole === 'SPECIALIST') ? 'none' : '';
    $('#user-modal-title').textContent = u ? 'Пользователь: ' + u.login : 'Новый пользователь';
    $('#u-access-box').style.display = (currentRole === 'ADMIN' || currentRole === 'SPECIALIST') ? 'none' : '';
    loadHouseChecks(u ? u.house_ids : []);
    $('#user-modal').classList.remove('hidden');
  }
  $('#u-role').addEventListener('change', function () {
    var r = this.value;
    $('#u-access-box').style.display = (r === 'ADMIN' || r === 'SPECIALIST') ? 'none' : '';
    var pw = $('#u-password');
    if (!$('#u-id').value) { pw.required = r !== 'SPECIALIST'; pw.placeholder = r === 'SPECIALIST' ? 'Необязателен для специалиста' : 'Минимум 8 символов'; }
    if ($('#u-must-change-wrap')) $('#u-must-change-wrap').style.display = ($('#u-id').value || r === 'SPECIALIST') ? 'none' : '';
    if (r === 'SPECIALIST' && !$('#u-call').checked) { $('#u-call').checked = true; }
  });
  $('#user-form').addEventListener('submit', async function (ev) {
    ev.preventDefault(); hideErr($('#user-err'));
    var id = $('#u-id').value;
    var role = $('#u-role').value;
    var houses = $$('#u-houses input:checked').map(function (c) { return c.value; });
    var phoneVal = $('#u-phone').value.trim();
    var phone = phoneVal ? phoneVal : null;
    var callFlag = $('#u-call').checked;
    var callLevel = ($('#u-call-level').value.trim() || 'main').toLowerCase();
    if (callFlag && !phone) throw { message: 'Для обзвона укажите номер телефона специалиста' };
    try {
      var saved;
      var hasSched = $('#u-has-schedule') ? $('#u-has-schedule').checked : false;
      var accessGroup = $('#u-access-group') ? $('#u-access-group').value.trim() : '';
      if (!id) {
        var mustChg = ($('#u-must-change') && role !== 'SPECIALIST') ? $('#u-must-change').checked : false;
        var body = { login: $('#u-login').value.trim(), full_name: $('#u-fullname').value.trim(), role: role, is_active: true, phone: phone, alarm_call_enabled: callFlag, call_level: callLevel, has_schedule: hasSched, access_group: accessGroup, must_change_password: mustChg };
        var pw = $('#u-password').value;
        if (role !== 'SPECIALIST') {
          if (pw.length < 8) throw { message: 'Пароль должен содержать не менее 8 символов' };
          body.password = pw;
        } else if (pw.length > 0) {
          if (pw.length < 8) throw { message: 'Пароль должен содержать не менее 8 символов' };
          body.password = pw;
        }
        saved = await api('POST', '/admin/users', body);
      } else {
        saved = await api('PATCH', '/admin/users/' + id, { full_name: $('#u-fullname').value.trim(), role: role, phone: phone, alarm_call_enabled: callFlag, call_level: callLevel, has_schedule: hasSched, access_group: accessGroup });
      }
      if (role !== 'ADMIN' && role !== 'SPECIALIST') await api('PUT', '/admin/users/' + saved.id + '/house-access', { house_ids: houses });
      $('#user-modal').classList.add('hidden');
      toast('Пользователь сохранён', 'ok'); loadUsers();
    } catch (e) { showErr($('#user-err'), e); }
  });

  // ---------- SHIFT / DUTY SCHEDULE ----------
  var schedUsers = [];
  var schedHouses = [];
  var schedTz = 'Asia/Yekaterinburg';
  var schedNowIso = null;
  var schedCache = [];
  var SCHED_STATUS = { active: ['сейчас', 'ok'], upcoming: ['предстоит', 'warn'], finished: ['завершена', ''] };
  function fmtSched(v) { return v ? String(v).replace('T', ' ').slice(0, 16) : '—'; }
  function fmtInTz(date, tz) {
    try {
      var parts = new Intl.DateTimeFormat('sv-SE', { timeZone: tz, year: 'numeric', month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit', hour12: false }).format(date);
      return parts.replace(' ', 'T');
    } catch (e) { return date.toISOString().slice(0, 16); }
  }
  async function loadScheduleRefs() {
    var res = await Promise.all([api('GET', '/admin/users?page_size=200'), api('GET', '/admin/boiler-houses?page_size=200')]);
    schedUsers = res[0].items || [];
    schedHouses = (res[1].items || []).filter(function (h) { return !h.is_deleted; });
    var sel = $('#sched-house'); var cur = sel.value;
    sel.innerHTML = '<option value="">Все объекты</option>' + schedHouses.map(function (h) { return '<option value="' + esc(h.id) + '">' + esc(h.code + ' · ' + h.name) + '</option>'; }).join('');
    sel.value = cur;
  }
  function fillScheduleSelects(userId, houseId) {
    var us = $('#s-user');
    var opts = schedUsers.map(function (u) {
      return '<option value="' + esc(u.id) + '">' + esc((u.full_name || u.login) + ' (' + u.login + ') · ' + u.role + (u.is_active ? '' : ' · отключён')) + '</option>';
    });
    us.innerHTML = opts.join('');
    if (userId && !schedUsers.some(function (u) { return u.id === userId; })) {
      us.innerHTML = '<option value="' + esc(userId) + '">' + esc(String(userId).slice(0, 8)) + '</option>' + us.innerHTML;
    }
    us.value = userId || (schedUsers.length ? (schedUsers.filter(function (u) { return u.role === 'SPECIALIST' && u.alarm_call_enabled && u.is_active; })[0] || schedUsers[0]).id : '');
    var hs = $('#s-house');
    hs.innerHTML = '<option value="">Все объекты</option>' + schedHouses.map(function (h) { return '<option value="' + esc(h.id) + '">' + esc(h.code + ' · ' + h.name) + '</option>'; }).join('');
    if (houseId && !schedHouses.some(function (h) { return h.id === houseId; })) hs.innerHTML += '<option value="' + esc(houseId) + '">' + esc(String(houseId).slice(0, 8)) + '</option>';
    hs.value = houseId || '';
  }
  async function loadSchedule() {
    hideErr($('#sched-err'));
    try {
      await loadScheduleRefs();
      var kind = $('#sched-kind').value, house = $('#sched-house').value;
      var q = '/admin/schedule?page_size=300' + (kind ? '&kind=' + encodeURIComponent(kind) : '') + (house ? '&house_id=' + encodeURIComponent(house) : '');
      var data = await api('GET', q);
      schedCache = data.items || [];
      var nowEl = $('#sched-now');
      try {
        var now = await api('GET', '/admin/schedule/now' + (house ? '?house_id=' + encodeURIComponent(house) : ''));
        schedTz = now.timezone || 'Asia/Yekaterinburg'; schedNowIso = now.local_time || null;
        var duty = (now.duty || []).map(function (x) { return esc((x.user_full_name || x.user_login || '—') + (x.house_code ? ' [' + x.house_code + ']' : ' [все объекты]')); }).join(', ');
        var shift = (now.shift || []).map(function (x) { return esc((x.user_full_name || x.user_login || '—') + (x.house_code ? ' [' + x.house_code + ']' : ' [все объекты]')); }).join(', ');
        var rc = (now.call_recipients || []).map(function (r, i) { return (i + 1) + '. ' + esc(r.full_name || r.login) + ' (' + esc(r.kind === 'duty' ? 'дежурство' : 'смена') + ')'; }).join(' · ');
        nowEl.innerHTML = '<b>Сейчас на дежурстве:</b> ' + (duty || '<span class="muted">никто</span>') +
          '<br><b>Сейчас на смене:</b> ' + (shift || '<span class="muted">никто</span>') +
          '<br><b>Очерёдность обзвона при аварии:</b> ' + (rc || '<span class="muted">дежурных/сменных специалистов с флагом обзвона нет — обзвон по call_level</span>') +
          '<div class="muted" style="margin-top:6px">Местное время (' + esc(schedTz) + '): ' + esc(fmtSched(now.local_time)) + '</div>';
        $('#s-tz-hint').textContent = 'Местное время в часовом поясе ' + schedTz + ' (SHIFT_TIMEZONE); на сервере хранится в UTC.';
      } catch (e) { nowEl.innerHTML = '<span class="muted">Не удалось получить текущее дежурство</span>'; }
      var tb = $('#sched-table tbody'); tb.innerHTML = '';
      schedCache.forEach(function (s) {
        var st = SCHED_STATUS[s.status] || [s.status || '—', ''];
        var tr = document.createElement('tr');
        tr.innerHTML = '<td><b>' + esc(s.user_full_name || s.user_login || '—') + '</b><div class="muted">' + esc(s.user_login || '') + (s.user_role ? ' · ' + esc(s.user_role) : '') + (s.user_phone ? ' · ' + esc(s.user_phone) : '') + '</div></td>' +
          '<td><span class="chip ' + (s.kind === 'duty' ? 'warn' : '') + '">' + esc(s.kind_label || s.kind) + '</span></td>' +
          '<td>' + (s.house_id ? esc((s.house_code || '') + ' · ' + (s.house_name || '')) : '<span class="muted">все объекты</span>') + '</td>' +
          '<td>' + esc(fmtSched(s.starts_at_local)) + '</td><td>' + esc(fmtSched(s.ends_at_local)) + '</td>' +
          '<td><span class="chip ' + st[1] + '">' + esc(st[0]) + '</span></td><td>' + (s.note ? esc(s.note) : '<span class="muted">—</span>') + '</td>' +
          '<td><div class="rowbtns"><button class="btn sm" data-act="edit">Изменить</button><button class="btn sm danger" data-act="del">Удалить</button></div></td>';
        tr.querySelector('[data-act="edit"]').addEventListener('click', function () { openScheduleModal(s); });
        tr.querySelector('[data-act="del"]').addEventListener('click', function (s) { return function () {
          window.__confirm('Удалить запись графика?', 'Запись «' + (s.kind_label || s.kind) + ': ' + (s.user_full_name || s.user_login || '') + '» будет удалена из графика.', async function () {
            try { await api('DELETE', '/admin/schedule/' + s.id); toast('Запись графика удалена', 'ok'); loadSchedule(); } catch (e) { toast(e.message, 'bad'); }
          });
        }; }(s));
        tb.appendChild(tr);
      });
      if (!schedCache.length) tb.innerHTML = '<tr><td colspan="8" class="muted">Записей графика нет</td></tr>';
    } catch (e) { showErr($('#sched-err'), e); }
  }
  function openScheduleModal(s) {
    hideErr($('#sched-form-err'));
    fillScheduleSelects(s ? s.user_id : null, s ? (s.house_id || '') : '');
    $('#s-id').value = s ? s.id : '';
    $('#s-kind').value = s ? s.kind : 'shift';
    $('#s-note').value = s ? (s.note || '') : '';
    if (s) {
      $('#s-start').value = s.starts_at_input || '';
      $('#s-end').value = s.ends_at_input || '';
    } else {
      var start = new Date();
      if (schedNowIso) { try { start = new Date(schedNowIso); } catch (e) {} }
      var end = new Date(start.getTime() + 8 * 3600 * 1000);
      $('#s-start').value = fmtInTz(start, schedTz);
      $('#s-end').value = fmtInTz(end, schedTz);
    }
    $('#schedule-modal-title').textContent = s ? 'Запись графика: ' + (s.kind_label || s.kind) : 'Новая запись графика';
    $('#schedule-modal').classList.remove('hidden');
  }
  $('#sched-new').addEventListener('click', function () { if (!schedUsers.length) { loadSchedule().then(function () { openScheduleModal(null); }); } else openScheduleModal(null); });
  $('#sched-refresh').addEventListener('click', loadSchedule);
  $('#sched-kind').addEventListener('change', loadSchedule);
  $('#sched-house').addEventListener('change', loadSchedule);
  $('#schedule-form').addEventListener('submit', async function (ev) {
    ev.preventDefault(); hideErr($('#sched-form-err'));
    var id = $('#s-id').value;
    var houseVal = $('#s-house').value;
    var body = {
      user_id: $('#s-user').value,
      house_id: houseVal ? houseVal : null,
      kind: $('#s-kind').value,
      note: $('#s-note').value.trim(),
      starts_at: $('#s-start').value,
      ends_at: $('#s-end').value
    };
    try {
      if (id) await api('PATCH', '/admin/schedule/' + id, body);
      else await api('POST', '/admin/schedule', body);
      $('#schedule-modal').classList.add('hidden');
      toast('Запись графика сохранена', 'ok'); loadSchedule();
    } catch (e) { showErr($('#sched-form-err'), e); }
  });

  // ---------- PEOPLE ----------
  async function loadPeople() {
    var q = $('#people-q').value.trim();
    try {
      var data = await api('GET', '/admin/people?page_size=200' + (q ? '&q=' + encodeURIComponent(q) : ''));
      var tb = $('#people-table tbody'); tb.innerHTML = '';
      for (var p of data.items) {
        var cards = [];
        try { cards = (await api('GET', '/admin/access-cards?person_id=' + p.id + '&page_size=50')).items; } catch (e) {}
        var tr = document.createElement('tr');
        tr.innerHTML = '<td>' + esc(p.full_name) + '</td><td>' + esc(p.position || '') + '</td><td>' + esc(p.organization || '') + '</td><td>' + (p.is_active ? '<span class="chip ok">активен</span>' : '<span class="chip bad">отключён</span>') + '</td><td>' + (cards.length ? cards.map(function (c) { return esc(c.card_masked); }).join(', ') : '<span class="muted">нет</span>') + '</td><td><div class="rowbtns"><button class="btn sm" data-act="card">Выпустить карту</button></div></td>';
        tr.querySelector('[data-act="card"]').addEventListener('click', function (p) { return async function () {
          var num = prompt('Номер карты для ' + p.full_name + ' (буквы, цифры, дефис)'); if (!num) return;
          try { await api('POST', '/admin/access-cards', { person_id: p.id, card_number: num.trim() }); toast('Карта выпущена (номер хранится только в виде хэша)', 'ok'); loadPeople(); } catch (e) { toast(e.message, 'bad'); }
        }; }(p));
        tb.appendChild(tr);
      }
      if (!data.items.length) tb.innerHTML = '<tr><td colspan="6" class="muted">Люди не найдены</td></tr>';
    } catch (e) { showErr($('#people-err'), e); }
  }
  $('#people-q').addEventListener('input', function () { clearTimeout(window.__pq); window.__pq = setTimeout(loadPeople, 250); });
  $('#person-new').addEventListener('click', async function () {
    var name = prompt('ФИО'); if (!name) return;
    var pos = prompt('Должность', '') || null; var org = prompt('Организация', '') || null;
    try { await api('POST', '/admin/people', { full_name: name.trim(), position: pos, organization: org }); toast('Человек создан', 'ok'); loadPeople(); } catch (e) { toast(e.message, 'bad'); }
  });

  // ---------- NOTIFICATION RULES ----------
  var RULE_CHANNELS = ['email', 'max', 'miko_pbx'];
  var RULE_CHANNEL_LABELS = { email: 'E-mail', max: 'MAX', miko_pbx: 'MikoPBX' };
  var RULE_DEFAULT_RECIPIENTS = {
    alarm: 'dispatcher@example.local; supervisor@example.local',
    call: '',
    warn: 'dispatcher@example.local',
    skud: 'security@example.local',
    energy: 'energy@example.local',
    source: 'dispatcher@example.local'
  };
  var rulesCache = [];
  async function loadRules() {
    hideErr($('#rules-err'));
    try {
      rulesCache = await api('GET', '/admin/notification-rules');
      var tb = $('#rules-table tbody'); tb.innerHTML = '';
      rulesCache.forEach(function (r) {
        var tr = document.createElement('tr');
        var chans = (r.channels || []).map(function (c) { return '<span class="chip">' + esc(RULE_CHANNEL_LABELS[c] || c) + '</span>'; }).join(' ') || '<span class="muted">—</span>';
        tr.innerHTML = '<td><b>' + esc(r.code) + '</b></td><td><span class="chip">' + esc(r.event_type) + '</span></td><td>' + esc(r.name) + '</td><td>' + (r.enabled ? '<span class="chip ok">включено</span>' : '<span class="chip bad">выключено</span>') + '</td><td>' + chans + '</td><td>' + (r.recipients ? esc(r.recipients) : '<span class="muted">—</span>') + '</td><td>' + esc(r.throttle_seconds) + '</td><td><button class="btn sm">Изменить</button></td>';
        tr.querySelector('button').addEventListener('click', function () { openRuleModal(r); });
        tb.appendChild(tr);
      });
      if (!rulesCache.length) tb.innerHTML = '<tr><td colspan="8" class="muted">Правила не найдены</td></tr>';
    } catch (e) { showErr($('#rules-err'), e); }
  }
  $('#rules-refresh').addEventListener('click', loadRules);
  function openRuleModal(r) {
    hideErr($('#rule-err'));
    $('#r-id').value = r.id; $('#r-code').value = r.code;
    $('#rule-modal-title').textContent = 'Правило: ' + r.name;
    $('#r-name').value = r.name || '';
    $('#r-event').value = r.event_type || '';
    $('#r-recipients').value = r.recipients || '';
    $('#r-throttle').value = r.throttle_seconds == null ? 0 : r.throttle_seconds;
    $('#r-enabled').checked = !!r.enabled;
    $('#r-template').value = r.template || '';
    var ch = r.channels || [];
    RULE_CHANNELS.forEach(function (c) { $('#r-ch-' + c).checked = ch.indexOf(c) >= 0; });
    var hasDefault = Object.prototype.hasOwnProperty.call(RULE_DEFAULT_RECIPIENTS, r.code);
    var defBox = $('#r-default-recipients');
    defBox.checked = false; defBox.parentElement.style.display = hasDefault ? '' : 'none';
    $('#rule-modal').classList.remove('hidden');
  }
  $('#rule-form').addEventListener('submit', async function (ev) {
    ev.preventDefault(); hideErr($('#rule-err'));
    var code = $('#r-code').value;
    var channels = RULE_CHANNELS.filter(function (c) { return $('#r-ch-' + c).checked; });
    var thr = parseInt($('#r-throttle').value, 10);
    if (isNaN(thr) || thr < 0) { showErr($('#rule-err'), { message: 'Пауза должна быть целым числом не меньше 0' }); return; }
    var recipients = $('#r-recipients').value.trim();
    if ($('#r-default-recipients').checked && Object.prototype.hasOwnProperty.call(RULE_DEFAULT_RECIPIENTS, code)) recipients = RULE_DEFAULT_RECIPIENTS[code];
    var tpl = $('#r-template').value.trim();
    var body = {
      name: $('#r-name').value.trim(),
      enabled: $('#r-enabled').checked,
      channels: channels,
      recipients: recipients,
      template: tpl || '{title}: {message} · {house}',
      throttle_seconds: thr
    };
    try {
      await api('PATCH', '/admin/notification-rules/' + $('#r-id').value, body);
      $('#rule-modal').classList.add('hidden');
      toast('Правило сохранено', 'ok'); loadRules();
    } catch (e) { showErr($('#rule-err'), e); }
  });

  // ---------- NOTIFICATION DELIVERIES ----------
  var DELIVERY_STATUS = {
    pending: ['в очереди', 'warn'], queued: ['вызов инициирован (ответ не подтверждён)', 'warn'],
    sent: ['отправлено', 'ok'], retrying: ['повтор…', 'warn'], failed: ['ошибка', 'bad'],
    answered: ['ответил', 'ok'], no_answer: ['нет ответа', 'bad'],
    quiet_hours: ['отложено (тихое окно)', 'warn']
  };
  var CALL_STATE = {
    pending: ['ожидает ответа', 'warn'], answered: ['ответил', 'ok'], no_answer: ['нет ответа', 'bad'],
    busy: ['занято', 'bad'], failed: ['ошибка', 'bad'], skipped: ['отменён', '']
  };
  var ALARM_CALL_STATE = {
    dialing: ['набор', 'warn'], waiting: ['ожидание', 'warn'], answered: ['ответил', 'ok'],
    exhausted: ['все номера исчерпаны', 'bad'], closed: ['закрыто', '']
  };
  var CLOSE_REASON = {
    acked: 'авария подтверждена', recovered: 'авария восстановлена',
    downgraded: 'понижена до предупреждения', repeat: 'прервано повтором', disabled: 'повторы отключены'
  };
  var REPEAT_STOP_REASON = {
    acked: 'подтверждена', recovered: 'восстановлена', downgraded: 'понижена до предупреждения',
    max_repeats: 'лимит повторов', disabled: 'повторы отключены'
  };
  function fmtUtc(v) { return v ? String(v).replace('T', ' ').slice(0, 19) : '—'; }
  async function loadDeliveries() {
    hideErr($('#del-err'));
    try {
      var ch = $('#del-channel').value;
      var data = await api('GET', '/admin/notification-deliveries?limit=200' + (ch ? '&channel=' + encodeURIComponent(ch) : ''));
      var tb = $('#del-table tbody'); tb.innerHTML = '';
      var cs = data.call_status || {};
      var bits = ['Обзвон MikoPBX: ' + (cs.enabled ? 'включён' : 'выключен') + ', ' + (cs.configured ? 'настроен' : 'не настроен')];
      if (cs.sequential) bits.push('обзвон последовательный (круги: ' + ((cs.escalation || []).join(' → ') || '—') + ', шаг ' + (cs.step_seconds || '—') + ' с)');
      if (cs.confirm_enabled) bits.push('подтверждение ответа по AMI: включено');
      if (cs.tts_enabled) bits.push('TTS: включён (голос ' + (cs.tts_voice || '—') + ')');
      if (cs.repeat_enabled) bits.push('повторы неподтверждённых аварий: каждые ' + (cs.repeat_interval_seconds || '—') + ' с, не более ' + (cs.repeat_max != null ? cs.repeat_max : '—'));
      var qh = data.quiet_hours || {};
      if (qh.enabled) bits.push('тихое окно ' + (qh.start || '—') + '–' + (qh.end || '—') + ' (' + (qh.timezone || '—') + ')' + (qh.active ? ' — сейчас активно, некритичные уведомления откладываются' : ''));
      else bits.push('тихое окно выключено');
      $('#del-status').textContent = bits.join(' · ');
      (data.items || []).forEach(function (d) {
        var st = DELIVERY_STATUS[d.status] || [d.status || '—', ''];
        var callInfo = '<span class="muted">—</span>';
        if (d.channel === 'miko_pbx') {
          var csi = CALL_STATE[d.call_state] || (d.call_state ? [d.call_state, ''] : ['ответ не подтверждён', 'warn']);
          callInfo = '<span class="chip ' + csi[1] + '">' + esc(csi[0]) + '</span>';
          if (d.escalation_level != null) callInfo += ' <span class="muted">круг ' + esc(d.escalation_level + 1) + '</span>';
          if (d.call_answered_at) callInfo += '<div class="muted">ответ: ' + esc(fmtUtc(d.call_answered_at)) + (d.call_duration_seconds != null ? ' · ' + esc(d.call_duration_seconds) + ' с' : '') + '</div>';
        }
        if (d.repeat_index > 0) callInfo += ' <span class="chip warn">повтор ' + esc(d.repeat_index) + '</span>';
        var tr = document.createElement('tr');
        var resp = (d.last_message || d.last_error || '') + (d.last_error && d.last_message ? ' · ' + d.last_error : '');
        tr.innerHTML = '<td class="muted">' + esc(fmtUtc(d.created_at)) + '</td><td><span class="chip">' + esc(d.channel) + '</span></td><td>' + esc(d.recipient || '—') + '</td><td><b>' + esc(d.subject || '') + '</b><div class="muted">' + esc(d.body || '') + '</div></td><td><span class="chip ' + st[1] + '">' + esc(st[0]) + '</span></td><td>' + callInfo + '</td><td>' + esc(d.attempts) + '</td><td>' + (resp ? esc(resp) : '<span class="muted">—</span>') + '</td>';
        tb.appendChild(tr);
      });
      if (!data.items || !data.items.length) tb.innerHTML = '<tr><td colspan="8" class="muted">Доставок пока нет</td></tr>';
      var ac = await api('GET', '/admin/alarm-calls?limit=100');
      var atb = $('#alarm-calls-table tbody'); atb.innerHTML = '';
      (ac.items || []).forEach(function (a) {
        var ast = ALARM_CALL_STATE[a.state] || [a.state || '—', ''];
        var stateHtml = '<span class="chip ' + ast[1] + '">' + esc(ast[0]) + '</span>';
        if (a.close_reason) stateHtml += '<div class="muted">' + esc(CLOSE_REASON[a.close_reason] || a.close_reason) + '</div>';
        var alarmHtml = '<b>' + esc(a.alarm_parameter || '—') + '</b><div class="muted">' + esc(a.alarm_message || '') + '</div>';
        if (a.repeat_count > 0) alarmHtml += '<div class="muted">повторов: ' + esc(a.repeat_count) + (a.last_repeat_at ? ' · последний ' + esc(fmtUtc(a.last_repeat_at)) : '') + (a.repeat_stop_reason ? ' · остановлено: ' + esc(REPEAT_STOP_REASON[a.repeat_stop_reason] || a.repeat_stop_reason) : '') + '</div>';
        else if (a.next_repeat_at) alarmHtml += '<div class="muted">следующий повтор: ' + esc(fmtUtc(a.next_repeat_at)) + '</div>';
        var atr = document.createElement('tr');
        atr.innerHTML = '<td class="muted">' + esc(fmtUtc(a.started_at)) + '</td><td>' + alarmHtml + '</td><td>' + stateHtml + '</td><td>' + esc(a.level_name || ('круг ' + (a.escalation_level + 1))) + '</td><td>' + esc(a.attempts) + '</td><td>' + esc(a.answered_by || '—') + '</td><td class="muted">' + esc(fmtUtc(a.answered_at)) + '</td><td class="muted">' + esc(fmtUtc(a.next_attempt_at)) + '</td>';
        atb.appendChild(atr);
      });
      if (!(ac.items || []).length) atb.innerHTML = '<tr><td colspan="8" class="muted">Обзвонов по авариям пока нет</td></tr>';
    } catch (e) { showErr($('#del-err'), e); }
  }
  $('#del-refresh').addEventListener('click', loadDeliveries);
  $('#del-channel').addEventListener('change', loadDeliveries);
  function tnHint() {
    var ch = $('#tn-channel').value;
    $('#tn-recipient-wrap').style.display = ch === 'miko_pbx' ? '' : '';
    $('#tn-recipient').placeholder = ch === 'miko_pbx' ? 'Телефон (пусто — все специалисты с флагом «Обзвон»)' : 'E-mail получателя';
    $('#tn-hint').textContent = ch === 'miko_pbx'
      ? 'Будет выполнен реальный Originate; если включён TTS (MIKO_PBX_TTS_ENABLED), фраза синтезируется из заголовка и текста. Статус «вызов инициирован» не подтверждает ответ абонента.'
      : 'Будет выполнена реальная отправка через SMTP (нужен SMTP_HOST).';
  }
  $('#del-test').addEventListener('click', function () { hideErr($('#tn-err')); tnHint(); $('#test-notify-modal').classList.remove('hidden'); });
  $('#tn-channel').addEventListener('change', tnHint);
  $('#test-notify-form').addEventListener('submit', async function (ev) {
    ev.preventDefault(); hideErr($('#tn-err'));
    var ch = $('#tn-channel').value;
    var body = { channel: ch, recipient: $('#tn-recipient').value.trim(), title: $('#tn-title').value.trim(), message: $('#tn-message').value.trim() };
    try {
      var r = await api('POST', '/admin/notification-deliveries/test', body);
      $('#test-notify-modal').classList.add('hidden');
      toast('Запущено тестовых доставок: ' + r.queued + ' — журнал обновится', 'ok');
      loadDeliveries();
    } catch (e) { showErr($('#tn-err'), e); }
  });

  // ---------- SOURCES (статусы источников данных / ПЛК) ----------
  var SOURCE_STATUS = {
    ok: ['данные поступают', 'ok'],
    no_data: ['НЕТ ДАННЫХ С ПЛК', 'bad'],
    disabled: ['ключ отключён', ''],
    unmonitored: ['не отслеживается', 'warn']
  };
  var SOURCE_SUMMARY = [
    ['ok', 'Данные поступают'],
    ['no_data', 'Нет данных с ПЛК'],
    ['unmonitored', 'Не отслеживается'],
    ['disabled', 'Ключ отключён']
  ];
  var sourcesCache = [];
  function computeSourceCounts(items) {
    var c = { ok: 0, no_data: 0, unmonitored: 0, disabled: 0 };
    (items || []).forEach(function (s) { if (c[s.status] != null) c[s.status]++; });
    return c;
  }
  function renderSourceSummary(data) {
    var box = $('#src-summary'); if (!box) return;
    var counts = data.status_counts || computeSourceCounts(data.items);
    box.innerHTML = SOURCE_SUMMARY.map(function (x) {
      return '<div class="src-card" data-status="' + x[0] + '"><div class="src-num">' + esc(counts[x[0]] || 0) + '</div><div class="src-label">' + esc(x[1]) + '</div></div>';
    }).join('');
  }
  function renderSources() {
    var tb = $('#src-table tbody'); if (!tb) return;
    var q = ($('#src-q').value || '').trim().toLowerCase();
    var stf = $('#src-status-filter').value;
    var items = sourcesCache.filter(function (s) {
      if (stf && s.status !== stf) return false;
      if (!q) return true;
      var hay = [s.code, s.name, (s.bound_houses || []).map(function (h) { return h.code + ' ' + h.name; }).join(' ')].join(' ').toLowerCase();
      return hay.indexOf(q) >= 0;
    });
    tb.innerHTML = '';
    items.forEach(function (s) {
      var st = SOURCE_STATUS[s.status] || [s.status || '—', ''];
      var houses = (s.bound_houses || []).map(function (h) { return h.code; }).join(', ') || '—';
      var c = s.counters || {};
      var counters = 'запросов: ' + (c.requests || 0) + ' · успешно: ' + (c.success || 0) + ' · ошибок: ' + (c.errors || 0) + ' · отказов аутентификации: ' + (c.auth_failures || 0) + '<div class="muted">heartbeat: ' + (c.heartbeats || 0) + ' · пакетов: ' + (c.telemetry_batches || 0) + ' · принято: ' + (c.samples_accepted || 0) + ' · отклонено: ' + (c.samples_rejected || 0) + '</div>';
      var last = s.last_telemetry_at ? esc(fmtUtc(s.last_telemetry_at)) + (s.last_telemetry_age_seconds != null ? '<div class="muted">' + esc(s.last_telemetry_age_seconds) + ' с назад</div>' : '') : '<span class="muted">данных не было</span>';
      var hb = s.last_heartbeat_at ? esc(fmtUtc(s.last_heartbeat_at)) : '<span class="muted">—</span>';
      var errHtml = s.last_error_code ? '<b>' + esc(s.last_error_code) + '</b><div class="muted">' + esc(fmtUtc(s.last_error_at)) + (s.last_error_message ? ' · ' + esc(s.last_error_message) : '') + '</div>' : '<span class="muted">—</span>';
      var mon = '<button class="btn sm" data-act="monitor">' + (s.monitor_enabled ? 'Мониторинг вкл.' : 'Мониторинг выкл.') + '</button>';
      if (!s.is_active) mon += ' <span class="chip bad">ключ отключён</span>';
      if (s.alert_state === 'no_data') mon += '<div class="muted">тревога с ' + esc(fmtUtc(s.alert_raised_at)) + '</div>';
      else if (s.alert_resolved_at) mon += '<div class="muted">восстановлено ' + esc(fmtUtc(s.alert_resolved_at)) + '</div>';
      var tr = document.createElement('tr');
      tr.innerHTML = '<td><b>' + esc(s.code) + '</b><div class="muted">' + esc((s.scopes || []).join(', ')) + '</div></td><td>' + esc(s.name) + '</td><td>' + esc(houses) + '</td><td><span class="chip ' + st[1] + '">' + esc(st[0]) + '</span></td><td class="muted">' + last + '</td><td class="muted">' + hb + '</td><td>' + esc(s.timeout_seconds) + '</td><td>' + counters + '</td><td>' + errHtml + '</td><td>' + mon + '</td>';
      tr.querySelector('[data-act="monitor"]').addEventListener('click', function (s) { return async function () {
        try { await api('PATCH', '/admin/integration-sources/' + s.id, { monitor_enabled: !s.monitor_enabled }); toast('Мониторинг источника обновлён', 'ok'); loadSources(); } catch (e) { toast(e.message, 'bad'); }
      }; }(s));
      tb.appendChild(tr);
    });
    if (!items.length) tb.innerHTML = '<tr><td colspan="10" class="muted">' + (sourcesCache.length ? 'Источники по фильтру не найдены' : 'Интеграционные источники не заведены') + '</td></tr>';
  }
  async function loadSources() {
    hideErr($('#src-err'));
    try {
      var data = await api('GET', '/admin/integration-sources');
      sourcesCache = data.items || [];
      var bits = ['Мониторинг источников: ' + (data.monitoring_enabled ? 'включён' : 'выключен') + ', порог по умолчанию ' + (data.default_timeout_seconds || '—') + ' с'];
      if (data.no_data_count) bits.push('источников без данных с ПЛК: ' + data.no_data_count);
      $('#src-status').textContent = bits.join(' · ');
      renderSourceSummary(data);
      renderSources();
    } catch (e) { showErr($('#src-err'), e); }
  }
  $('#src-refresh').addEventListener('click', loadSources);
  $('#src-q').addEventListener('input', function () { clearTimeout(window.__sq); window.__sq = setTimeout(renderSources, 200); });
  $('#src-status-filter').addEventListener('change', renderSources);

  // ---------- SHIFTS (приём / передача смены) ----------
  var SH_KIND = { accept: ['Приём смены', 'ok'], handover: ['Передача смены', 'warn'] };
  var SH_STATE = { accepted: ['смена принята', 'ok'], handed_over: ['смена передана', 'ok'] };
  var shiftsCache = [];
  async function loadShifts() {
    hideErr($('#sh-err'));
    try {
      var houses = (await api('GET', '/admin/boiler-houses?page_size=200')).items || [];
      var hsel = $('#sh-house'); var cur = hsel.value;
      hsel.innerHTML = '<option value="">Все объекты</option>' + houses.map(function (h) { return '<option value="' + esc(h.id) + '">' + esc(h.code + ' · ' + h.name) + '</option>'; }).join('');
      hsel.value = cur;
      var kind = $('#sh-kind').value, house = hsel.value;
      var data = await api('GET', '/admin/shifts?page_size=200' + (kind ? '&kind=' + encodeURIComponent(kind) : '') + (house ? '&house_id=' + encodeURIComponent(house) : ''));
      shiftsCache = data.items || [];
      var tb = $('#sh-table tbody'); tb.innerHTML = '';
      shiftsCache.forEach(function (s) {
        var k = SH_KIND[s.kind] || [s.kind_label || s.kind, ''];
        var st = SH_STATE[s.state] || [s.state_label || s.state, ''];
        var tr = document.createElement('tr');
        var sum = s.summary || {};
        var who = esc(s.user_name || '—') + (s.received_by_name ? ' <span class="muted">→ ' + esc(s.received_by_name) + '</span>' : '');
        var rep = s.report_id ? '<button class="btn sm" data-act="rep">Отчёт</button>' : '<span class="muted">—</span>';
        tr.innerHTML = '<td class="muted">' + esc(fmtUtc(s.created_at)) + '</td>' +
          '<td><span class="chip ' + k[1] + '">' + esc(k[0]) + '</span></td>' +
          '<td>' + esc(fmtSched(s.shift_start_local)) + ' – ' + esc(fmtSched(s.shift_end_local)) + '<div class="muted">' + esc(s.shift === 'day' ? 'дневная' : 'ночная') + ' · ' + esc(s.timezone || '') + '</div></td>' +
          '<td>' + esc(s.user_name || '—') + '</td>' +
          '<td>' + (s.house_id ? '<span class="muted">объект ' + esc(String(s.house_id).slice(0, 8)) + '</span>' : '<span class="muted">все объекты</span>') + '</td>' +
          '<td>' + who + '</td>' +
          '<td><span class="chip ' + st[1] + '">' + esc(st[0]) + '</span></td>' +
          '<td>' + rep + '</td>' +
          '<td>' + (s.report_id ? '<div class="rowbtns"><button class="btn sm ghost" data-act="csv">CSV</button></div>' : '') + '</td>';
        var repBtn = tr.querySelector('[data-act="rep"]');
        if (repBtn) repBtn.addEventListener('click', function (s) { return function () { openShiftReport(s); }; }(s));
        var csvBtn = tr.querySelector('[data-act="csv"]');
        if (csvBtn) csvBtn.addEventListener('click', function (s) { return function () { downloadShiftCsv(s); }; }(s));
        tb.appendChild(tr);
      });
      if (!shiftsCache.length) tb.innerHTML = '<tr><td colspan="9" class="muted">Записей нет</td></tr>';
    } catch (e) { showErr($('#sh-err'), e); }
  }
  $('#sh-refresh').addEventListener('click', loadShifts);
  $('#sh-kind').addEventListener('change', loadShifts);
  $('#sh-house').addEventListener('change', loadShifts);
  async function openShiftReport(s) {
    try {
      var rep = await api('GET', '/admin/shifts/' + s.id + '/report');
      var sum = rep.summary || {};
      var lines = [];
      lines.push('<b>Отчёт о передаче смены</b> №' + esc(String(rep.record_id || '').slice(0, 8)) + ' · ' + esc(rep.generated_at || ''));
      lines.push('Передал: <b>' + esc(rep.user || '—') + '</b> → Принял: <b>' + esc(rep.received_by || '—') + '</b>');
      lines.push('Смена: ' + esc((rep.shift || {}).label || '') + ' · ' + esc((rep.shift || {}).local_date || '') + ' · ' + esc((rep.shift || {}).start || '') + ' – ' + esc((rep.shift || {}).end || '') + ' (' + esc(rep.timezone || '') + ')');
      lines.push('Объектов: ' + esc(sum.houses_total || 0) + ', на связи: ' + esc(sum.houses_on_line || 0) + ((sum.houses_offline || []).length ? ', без связи: ' + esc((sum.houses_offline || []).join(', ')) : ''));
      lines.push('Активных аварий: ' + esc(sum.alarms_active || 0) + ', предупреждений: ' + esc(sum.warnings_active || 0) + ', не принято: ' + esc(sum.unacked_active || 0) + '. Аварий за смену: ' + esc(sum.alarms_in_shift || 0) + ', действий: ' + esc(sum.actions_in_shift || 0) + ', заметок: ' + esc(sum.notes_in_shift || 0));
      if (rep.comment) lines.push('Комментарий: ' + esc(rep.comment));
      (rep.checklist || []).forEach(function (c) { lines.push((c.checked ? '☑' : '☐') + ' ' + esc(c.title) + (c.comment ? ' — ' + esc(c.comment) : '')); });
      (rep.handover_notes || []).forEach(function (t) { lines.push('Заметка следующей смене: ' + esc(t)); });
      (rep.open_alarms || (sum.open_alarms || [])).slice(0, 30).forEach(function (a) { lines.push('Авария: ' + esc(a.parameter_code || '') + ' — ' + esc(a.message || '') + (a.acked_at ? ' (принята)' : ' (не принята)')); });
      var box = $('#sh-report-modal'); if (!box) {
        box = document.createElement('div'); box.className = 'modal hidden'; box.id = 'sh-report-modal';
        box.innerHTML = '<div class="dialog wide"><h3 id="sh-report-title">Отчёт о передаче смены</h3><div id="sh-report-body" style="font-size:12.5px;line-height:1.6"></div><div class="actions"><button type="button" class="btn ghost" data-sh-report-close>Закрыть</button><button type="button" class="btn" id="sh-report-csv">Скачать CSV</button></div></div>';
        document.body.appendChild(box);
      }
      $('#sh-report-body').innerHTML = lines.join('<br>');
      var csvB = $('#sh-report-csv');
      var fresh = csvB.cloneNode(true); csvB.parentNode.replaceChild(fresh, csvB);
      fresh.addEventListener('click', function () { downloadShiftCsv(s); });
      box.querySelector('[data-sh-report-close]').onclick = function () { box.classList.add('hidden'); };
      box.classList.remove('hidden');
    } catch (e) { toast(e.message, 'bad'); }
  }
  async function downloadShiftCsv(s) {
    try {
      var r = await fetch(API + '/admin/shifts/' + s.id + '/report/export', { headers: token ? { 'Authorization': 'Bearer ' + token } : {}, credentials: 'same-origin' });
      if (!r.ok) throw new Error('Ошибка экспорта ' + r.status);
      var blob = await r.blob();
      var a = document.createElement('a'); a.href = URL.createObjectURL(blob); a.download = 'shift-handover-' + String(s.id).slice(0, 8) + '.csv';
      document.body.appendChild(a); a.click(); a.remove(); setTimeout(function () { URL.revokeObjectURL(a.href); }, 1500);
    } catch (e) { toast(e.message, 'bad'); }
  }

  // ---------- INFRASTRUCTURE (/health/ready, backups, key rotation) ----------
  var BACKUP_STATUS = { ok: ['выполнено', 'ok'], running: ['выполняется', 'warn'], failed: ['ошибка', 'bad'] };
  var BACKUP_TRIGGER = { scheduled: 'по расписанию', manual: 'вручную', cli: 'CLI' };
  function fmtBytes(n) {
    if (n == null || Number.isNaN(Number(n))) return '—';
    var v = Number(n);
    if (v < 1024) return v + ' Б';
    if (v < 1024 * 1024) return (v / 1024).toFixed(1) + ' КБ';
    return (v / (1024 * 1024)).toFixed(2) + ' МБ';
  }
  async function loadInfra() {
    hideErr($('#infra-err'));
    try {
      var data = await api('GET', '/admin/infrastructure?backups_limit=25');
      renderInfra(data);
    } catch (e) { showErr($('#infra-err'), e); }
  }
  function renderInfra(data) {
    var h = data.health || {}, ready = h.ready || {}, b = data.backups || {}, sec = data.security || {};
    var jwt = sec.jwt || {}, enc = sec.connection_encryption || {}, sess = sec.sessions || {}, pwds = sec.passwords || {};
    var cards = $('#infra-cards');
    if (cards) {
      var pgOk = ready.postgres === 'ok', rdOk = ready.redis === 'ok';
      cards.innerHTML =
        '<div class="src-card" data-status="' + (pgOk ? 'ok' : 'no_data') + '"><div class="src-num">' + (pgOk ? 'OK' : 'ОШИБКА') + '</div><div class="src-label">PostgreSQL' + (ready.postgres_latency_ms != null ? ' · ' + esc(ready.postgres_latency_ms) + ' мс' : (ready.postgres_error ? ' · ' + esc(ready.postgres_error) : '')) + '</div></div>' +
        '<div class="src-card" data-status="' + (rdOk ? 'ok' : 'no_data') + '"><div class="src-num">' + (rdOk ? 'OK' : 'ОШИБКА') + '</div><div class="src-label">Redis' + (ready.redis_latency_ms != null ? ' · ' + esc(ready.redis_latency_ms) + ' мс' : (ready.redis_error ? ' · ' + esc(ready.redis_error) : '')) + '</div></div>' +
        '<div class="src-card" data-status="' + (b.last_ok ? 'ok' : 'unmonitored') + '"><div class="src-num">' + (b.last_ok ? esc(fmtBytes(b.last_ok.size_bytes)) : 'НЕТ') + '</div><div class="src-label">Последняя копия' + (b.last_ok ? ' · ' + esc(fmtUtc(b.last_ok.started_at)) : '') + '</div></div>' +
        '<div class="src-card" data-status="' + (enc.needs_reencrypt_total > 0 || enc.undecryptable_total > 0 ? 'unmonitored' : 'ok') + '"><div class="src-num">' + esc(sess.active_count || 0) + '</div><div class="src-label">Активных сессий · ждут смены пароля: ' + esc(pwds.pending_mandatory_change_count || 0) + '</div></div>';
    }
    var det = $('#infra-details');
    if (det) {
      var compHtml = (h.components || []).map(function (c) {
        var chip = c.state === 'ok' ? '<span class="chip ok">в норме</span>' : '<span class="chip bad">отказ</span>';
        var extra = c.last_error_code ? ' · код: <b>' + esc(c.last_error_code) + '</b>' : '';
        return '<div><b>' + esc(c.label) + ':</b> ' + chip + ' · проверено: ' + esc(fmtUtc(c.last_checked_at)) + extra + '</div>';
      }).join('');
      var schedDesc = b.enabled ? ('включено · ' + (b.schedule_time ? ('ежедневно в ' + esc(b.schedule_time) + ' (' + esc(b.timezone) + ')') : ('каждые ' + esc(b.interval_seconds) + ' с'))) : 'выключено (BACKUP_ENABLED=false)';
      det.innerHTML =
        '<div style="display:grid;grid-template-columns:repeat(auto-fit,minmax(300px,1fr));gap:14px">' +
          '<div><h4 style="margin:0 0 6px">Мониторинг /health/ready</h4>' +
            '<div class="muted" style="margin-bottom:6px">Фоновый монитор: <b>' + (h.enabled ? 'включён' : 'выключен') + '</b> · интервал ' + esc(h.interval_seconds || 30) + ' с · порог сбоев: ' + esc(h.fail_threshold || 1) + '</div>' +
            compHtml +
          '</div>' +
          '<div><h4 style="margin:0 0 6px">Резервное копирование PostgreSQL</h4>' +
            '<div>Каталог (<b>BACKUP_DIR</b>): <b>' + (b.target_dir ? esc(b.target_dir) : '<span class="muted">не задан</span>') + '</b>' + (b.is_unc ? ' <span class="chip">сетевой UNC</span>' : '') + '</div>' +
            '<div>Расписание: ' + schedDesc + '</div>' +
            '<div>Хранение: последних <b>' + esc(b.keep_count) + '</b> шт. / <b>' + esc(b.keep_days) + '</b> сут. · pg_dump: ' + (b.pg_dump_available ? '<span class="chip ok">найден</span>' : '<span class="chip bad">не найден</span>') + ' · pg_restore: ' + (b.pg_restore_available ? '<span class="chip ok">найден</span>' : '<span class="chip bad">не найден</span>') + '</div>' +
          '</div>' +
          '<div><h4 style="margin:0 0 6px">Ротация ключей и сессии</h4>' +
            '<div>JWT (' + esc(jwt.algorithm || 'HS256') + '): отпечаток <code>' + esc(jwt.active_key_fingerprint || '—') + '</code> · прежних секретов в окне ротации: <b>' + esc(jwt.previous_keys_count || 0) + '</b></div>' +
            '<div>AES-GCM подключений: отпечаток <code>' + esc(enc.active_key_fingerprint || '—') + '</code> · прежних ключей: <b>' + esc(enc.previous_keys_count || 0) + '</b> · требуют перешифровки: <b>' + esc(enc.needs_reencrypt_total || 0) + '</b></div>' +
            '<div class="rowbtns" style="margin-top:8px">' +
              '<button type="button" class="btn sm" id="infra-reencrypt">Перешифровать секреты подключений</button>' +
              '<button type="button" class="btn sm danger" id="infra-revoke-sessions">Отозвать сессии пользователей</button>' +
            '</div>' +
          '</div>' +
        '</div>';
      var reBtn = $('#infra-reencrypt');
      if (reBtn) reBtn.addEventListener('click', function () {
        window.__confirm('Перешифровать параметры подключений?', 'Секреты камер и контроллеров СКУД будут атомарно перешифрованы текущим ключом CONNECTION_ENCRYPTION_KEY и записаны в аудит без раскрытия секретов.', async function () {
          try {
            var r = await api('POST', '/admin/infrastructure/rotate-connection-keys', { dry_run: false });
            toast('Перешифровано записей: ' + r.total_rotated + ' (камер: ' + r.cameras_rotated + ', контроллеров: ' + r.controllers_rotated + ')', 'ok');
            loadInfra();
          } catch (e) { showErr($('#infra-err'), e); toast(e.message, 'bad'); }
        });
      });
      var revBtn = $('#infra-revoke-sessions');
      if (revBtn) revBtn.addEventListener('click', function () {
        window.__confirm('Отозвать активные сессии?', 'Все активные refresh-сессии пользователей (кроме вашей текущей сессии администратора) будут отозваны.', async function () {
          try {
            var r = await api('POST', '/admin/infrastructure/sessions/revoke-all', { keep_current: true, reason: 'admin_security_rotation' });
            toast('Отозвано активных сессий: ' + r.sessions_revoked, 'ok');
            loadInfra();
          } catch (e) { showErr($('#infra-err'), e); toast(e.message, 'bad'); }
        });
      });
    }
    var tb = $('#backups-table tbody');
    if (tb) {
      tb.innerHTML = '';
      var runs = b.runs || [];
      runs.forEach(function (r) {
        var st = BACKUP_STATUS[r.status] || [r.status || '—', ''];
        var sha = r.sha256 ? '<code title="' + esc(r.sha256) + '">' + esc(r.sha256.slice(0, 16)) + '…</code>' : '<span class="muted">—</span>';
        var whoErr = esc(r.triggered_by_login || '—') + (r.error_message ? '<div class="muted" style="color:var(--red)">' + esc((r.error_code ? r.error_code + ': ' : '') + r.error_message) + '</div>' : (r.pruned_count ? '<div class="muted">удалено старых: ' + esc(r.pruned_count) + '</div>' : ''));
        var tr = document.createElement('tr');
        tr.innerHTML =
          '<td class="muted">' + esc(fmtUtc(r.started_at)) + '</td>' +
          '<td>' + esc(BACKUP_TRIGGER[r.trigger] || r.trigger) + '</td>' +
          '<td><span class="chip ' + st[1] + '">' + esc(st[0]) + '</span></td>' +
          '<td>' + (r.target_dir ? esc(r.target_dir) : '<span class="muted">—</span>') + '</td>' +
          '<td>' + (r.filename ? '<b>' + esc(r.filename) + '</b>' : '<span class="muted">—</span>') + '</td>' +
          '<td>' + esc(fmtBytes(r.size_bytes)) + '</td>' +
          '<td>' + sha + '</td>' +
          '<td>' + (r.duration_ms != null ? esc(r.duration_ms) : '—') + '</td>' +
          '<td>' + whoErr + '</td>';
        tb.appendChild(tr);
      });
      if (!runs.length) tb.innerHTML = '<tr><td colspan="9" class="muted">Резервные копии ещё не создавались</td></tr>';
    }
  }
  if ($('#infra-refresh')) $('#infra-refresh').addEventListener('click', loadInfra);
  if ($('#infra-health-check')) $('#infra-health-check').addEventListener('click', async function () {
    hideErr($('#infra-err'));
    try {
      var r = await api('POST', '/admin/infrastructure/health/check', {});
      var ready = (r.health && r.health.ready) || {};
      toast('Готовность: ' + (ready.status === 'ok' ? 'PostgreSQL и Redis в норме' : 'деградация (' + (ready.postgres !== 'ok' ? 'PostgreSQL ' : '') + (ready.redis !== 'ok' ? 'Redis' : '') + ')'), ready.status === 'ok' ? 'ok' : 'bad');
      loadInfra();
    } catch (e) { showErr($('#infra-err'), e); toast(e.message, 'bad'); }
  });
  if ($('#infra-backup-run')) $('#infra-backup-run').addEventListener('click', async function () {
    hideErr($('#infra-err'));
    var btn = this; btn.disabled = true;
    try {
      var r = await api('POST', '/admin/infrastructure/backups/run', {});
      toast('Резервная копия создана: ' + ((r.run && r.run.filename) || 'OK'), 'ok');
      loadInfra();
    } catch (e) { showErr($('#infra-err'), e); toast(e.message, 'bad'); loadInfra(); }
    finally { btn.disabled = false; }
  });

  // ---------- AUDIT ----------
  function auditQuery() {
    var ent = $('#audit-entity').value, q = $('#audit-q').value.trim();
    var qs = '';
    if (ent) qs += '&entity_type=' + encodeURIComponent(ent);
    if (q) qs += '&q=' + encodeURIComponent(q);
    var from = $('#audit-from') ? $('#audit-from').value : '', to = $('#audit-to') ? $('#audit-to').value : '';
    if (from) qs += '&date_from=' + encodeURIComponent(new Date(from).toISOString());
    if (to) qs += '&date_to=' + encodeURIComponent(new Date(to).toISOString());
    return qs;
  }
  async function exportAudit() {
    try {
      var r = await fetch(API + '/admin/audit-log/export?limit=200000' + auditQuery(), { headers: token ? { 'Authorization': 'Bearer ' + token } : {}, credentials: 'same-origin' });
      if (!r.ok) throw new Error('Ошибка экспорта ' + r.status);
      var blob = await r.blob();
      var a = document.createElement('a'); a.href = URL.createObjectURL(blob); a.download = 'audit-log.csv';
      document.body.appendChild(a); a.click(); a.remove(); setTimeout(function () { URL.revokeObjectURL(a.href); }, 1500);
      toast('Экспорт аудита сформирован (записан в журнал аудита)', 'ok');
    } catch (e) { toast(e.message, 'bad'); }
  }
  async function loadAudit() {
    var ent = $('#audit-entity').value, q = $('#audit-q').value.trim();
    try {
      var data = await api('GET', '/admin/audit-log?page_size=200' + auditQuery());
      var tb = $('#audit-table tbody'); tb.innerHTML = '';
      data.items.forEach(function (a) {
        var tr = document.createElement('tr');
        tr.innerHTML = '<td class="muted">' + esc((a.created_at || '').replace('T', ' ').slice(0, 19)) + '</td><td>' + esc(a.actor_login || '—') + '</td><td>' + esc(a.actor_role || '') + '</td><td><b>' + esc(a.action) + '</b></td><td>' + esc(a.entity_type) + (a.entity_id ? ' <span class="muted">' + esc(String(a.entity_id).slice(0, 8)) + '</span>' : '') + '</td><td>' + esc(a.house_id ? String(a.house_id).slice(0, 8) : '') + '</td><td class="mono">' + (a.before_data || a.after_data ? esc(JSON.stringify({ before: a.before_data, after: a.after_data })) : '') + '</td>';
        tb.appendChild(tr);
      });
      if (!data.items.length) tb.innerHTML = '<tr><td colspan="7" class="muted">Записей нет</td></tr>';
    } catch (e) { toast(e.message, 'bad'); }
  }
  $('#audit-refresh').addEventListener('click', loadAudit);
  if ($('#audit-export')) $('#audit-export').addEventListener('click', exportAudit);
  $('#audit-entity').addEventListener('change', loadAudit);
  if ($('#audit-from')) $('#audit-from').addEventListener('change', loadAudit);
  if ($('#audit-to')) $('#audit-to').addEventListener('change', loadAudit);
  // Экспорт аварий из админ-панели (все объекты, с учётом фильтров «Котельные»).
  async function exportAdminAlarms() {
    try {
      var r = await fetch(API + '/admin/alarms/export', { headers: token ? { 'Authorization': 'Bearer ' + token } : {}, credentials: 'same-origin' });
      if (!r.ok) throw new Error('Ошибка экспорта ' + r.status);
      var blob = await r.blob();
      var a = document.createElement('a'); a.href = URL.createObjectURL(blob); a.download = 'alarms.csv';
      document.body.appendChild(a); a.click(); a.remove(); setTimeout(function () { URL.revokeObjectURL(a.href); }, 1500);
      toast('Экспорт аварий сформирован (записан в журнал аудита)', 'ok');
    } catch (e) { toast(e.message, 'bad'); }
  }
  var ahBtn = document.createElement('button'); ahBtn.className = 'btn ghost'; ahBtn.id = 'houses-export-alarms'; ahBtn.type = 'button'; ahBtn.textContent = 'Экспорт аварий (CSV)';
  var hTools = document.querySelector('#tab-houses .tools');
  if (hTools) { hTools.insertBefore(ahBtn, hTools.querySelector('#house-new')); ahBtn.addEventListener('click', exportAdminAlarms); }
  $('#audit-q').addEventListener('input', function () { clearTimeout(window.__aq); window.__aq = setTimeout(loadAudit, 300); });

  // ---------- HOUSES ----------
  async function loadHouses() {
    var q = $('#houses-q').value.trim();
    try {
      var data = await api('GET', '/admin/boiler-houses?page_size=200' + (q ? '&q=' + encodeURIComponent(q) : ''));
      var tb = $('#houses-table tbody'); tb.innerHTML = '';
      for (var h of data.items) {
        var stCls = h.status === 'normal' ? 'ok' : (h.status === 'offline' ? 'bad' : 'warn');
        var stTxt = { normal: 'норма', warn: 'внимание', alarm: 'авария', offline: 'нет связи' }[h.status] || h.status;
        var tr = document.createElement('tr');
        tr.innerHTML = '<td><b>' + esc(h.code) + '</b></td><td>' + esc(h.name) + (h.is_deleted ? ' <span class="chip bad">удалена</span>' : '') + '</td><td>' + esc(h.address) + '</td><td><span class="chip ' + stCls + '">' + esc(stTxt) + '</span></td><td>v' + esc(h.version) + '</td><td><div class="rowbtns"><button class="btn sm" data-act="open">Открыть</button>' + (h.is_deleted ? '' : '<button class="btn sm danger" data-act="del">Удалить</button>') + '</div></td>';
        tr.querySelector('[data-act="open"]').addEventListener('click', function (h) { return function () { openHouse(h.id); }; }(h));
        var d = tr.querySelector('[data-act="del"]');
        if (d) d.addEventListener('click', function (h) { return function () { window.__confirm('Удалить котельную?', 'Мягкое удаление: телеметрия и история сохранятся. Объект ' + h.name + ' перестанет отображаться пользователям.', async function () {
          try { await api('DELETE', '/admin/boiler-houses/' + h.id); toast('Котельная удалена (мягко)', 'ok'); loadHouses(); $('#house-detail').classList.add('hidden'); } catch (e) { toast(e.message, 'bad'); }
        }); }; }(h));
        tb.appendChild(tr);
      }
      if (!data.items.length) tb.innerHTML = '<tr><td colspan="6" class="muted">Котельные не найдены</td></tr>';
    } catch (e) { showErr($('#houses-err'), e); }
  }
  $('#houses-q').addEventListener('input', function () { clearTimeout(window.__hq); window.__hq = setTimeout(loadHouses, 250); });

  async function openHouse(id) {
    var box = $('#house-detail'); box.classList.remove('hidden'); box.innerHTML = '<div class="detail-card muted">Загрузка…</div>';
    try {
      var h = await api('GET', '/admin/boiler-houses/' + id);
      var html = '<div class="detail-card"><h4>' + esc(h.code) + ' · ' + esc(h.name) + ' <span class="chip ' + (h.status === 'normal' ? 'ok' : h.status === 'offline' ? 'bad' : 'warn') + '">' + esc(h.status) + '</span></h4>';
      html += '<div class="grid4"><label>Название<input data-f="name" value="' + esc(h.name) + '"></label><label>Короткое имя<input data-f="short_name" value="' + esc(h.short_name) + '"></label><label>Адрес<input data-f="address" value="' + esc(h.address) + '"></label><label>Часовой пояс<input data-f="timezone" value="' + esc(h.timezone) + '"></label><label>Карта X<input data-f="map_x" type="number" step="any" value="' + esc(h.map_x == null ? '' : h.map_x) + '"></label><label>Карта Y<input data-f="map_y" type="number" step="any" value="' + esc(h.map_y == null ? '' : h.map_y) + '"></label><label>Широта<input data-f="latitude" type="number" step="any" value="' + esc(h.latitude == null ? '' : h.latitude) + '"></label><label>Долгота<input data-f="longitude" type="number" step="any" value="' + esc(h.longitude == null ? '' : h.longitude) + '"></label></div><div class="actions"><button class="btn sm" id="hd-save">Сохранить (v' + h.version + ')</button></div></div>';
      html += dynTable('Котлы', h.boilers, ['code', 'name', 'model', 'nominal_thermal_power_mw', 'nominal_electric_power_kw', 'load_share'], { code: 'Код', name: 'Название', model: 'Модель', nominal_thermal_power_mw: 'Мощн. тепл., МВт', nominal_electric_power_kw: 'Мощн. эл., кВт', load_share: 'Доля нагрузки' });
      html += dynTable('Параметры', h.parameters, ['code', 'name', 'unit', 'source_tag', 'min_value', 'warn_low', 'warn_high', 'alarm_low', 'alarm_high', 'max_value', 'base_value'], { code: 'Код', name: 'Название', unit: 'Ед.', source_tag: 'Тег', min_value: 'min', warn_low: 'warn_low', warn_high: 'warn_high', alarm_low: 'alarm_low', alarm_high: 'alarm_high', max_value: 'max', base_value: 'base' }, '/parameters');
      html += dynTable('Камеры', h.cameras.map(function (c) { return { code: c.code, name: c.name, location: c.location, protocol: c.protocol, sort_order: c.sort_order }; }), ['code', 'name', 'location', 'protocol'], { code: 'Код', name: 'Название', location: 'Расположение', protocol: 'Протокол' });
      html += dynTable('Точки доступа', h.access_points.map(function (a) { return { code: a.code, name: a.name, kind: a.kind, location: a.location, remote_open_enabled: !!a.remote_open_enabled, default_open_seconds: a.default_open_seconds, access_group: a.access_group || '', remote_open_blocked: !!a.remote_open_blocked, remote_open_window_start: a.remote_open_window_start || '', remote_open_window_end: a.remote_open_window_end || '', connection_state: a.connection_state, lock_state: a.lock_state, door_state: a.door_state }; }), ['code', 'name', 'kind', 'location', 'remote_open_enabled', 'default_open_seconds', 'access_group', 'remote_open_blocked', 'remote_open_window_start', 'remote_open_window_end', 'connection_state', 'lock_state', 'door_state'], { code: 'Код', name: 'Название', kind: 'Тип', location: 'Расположение', remote_open_enabled: 'Удал. откр.', default_open_seconds: 'Сек. откр.', access_group: 'Группа удал. откр.', remote_open_blocked: 'Запрет удал. откр.', remote_open_window_start: 'Окно с (ЧЧ:ММ)', remote_open_window_end: 'Окно до (ЧЧ:ММ)', connection_state: 'Связь', lock_state: 'Замок', door_state: 'Дверь' }, '/access-points');
      html += '<div class="detail-card"><h4>Контроллер СКУД и проверка соединения</h4>' + (h.access_controllers.length ? h.access_controllers.map(function (c) { return '<div class="rowbtns" style="margin-bottom:6px"><span class="chip">' + esc(c.code) + '</span> ' + esc(c.vendor) + ' · ' + esc(c.adapter_type) + ' · <span class="chip ' + (c.connection_state === 'online' ? 'ok' : c.connection_state === 'unknown' ? 'warn' : 'bad') + '">' + esc(c.connection_state) + '</span> <button class="btn sm" data-test-ctrl="' + c.id + '">Проверить соединение</button></div>'; }).join('') : '<span class="muted">Контроллер не настроен</span>') + '</div>';
      html += '<div class="detail-card"><h4>Камеры: состояние</h4>' + (h.cameras.length ? h.cameras.map(function (c) { return '<div class="rowbtns" style="margin-bottom:6px"><span class="chip">' + esc(c.code) + '</span> ' + esc(c.name) + ' · <span class="chip ' + (c.state === 'online' ? 'ok' : c.state === 'unknown' ? 'warn' : 'bad') + '">' + esc(c.state) + '</span> ' + (c.is_simulated ? '<span class="chip warn">симулятор</span>' : '') + ' <button class="btn sm" data-test-cam="' + c.id + '">Проверить соединение</button></div>'; }).join('') : '<span class="muted">Камер нет</span>') + '</div>';
      box.innerHTML = html;
      var hd = box.querySelector('#hd-save');
      hd.addEventListener('click', async function () {
        var body = {};
        $$('[data-f]', box).forEach(function (inp) { var v = inp.value.trim(); body[inp.dataset.f] = (inp.type === 'number') ? (v === '' ? null : Number(v)) : v; });
        try { await api('PATCH', '/admin/boiler-houses/' + id, body, { headers: { 'If-Match': '"' + h.version + '"' } }); toast('Котельная сохранена', 'ok'); openHouse(id); loadHouses(); } catch (e) { toast(e.message, 'bad'); }
      });
      // Background connection tests: POST starts a task (202), the result is polled via the entity's status URL.
      async function runBgTest(houseId, startPath, statusPath, id, label) {
        try {
          var started = await api('POST', startPath);
          var taskId = started.task_id || '';
          toast(label + ': проверка запущена в фоне…', '');
          var tries = 0;
          while (tries < 60) {
            await new Promise(function (r) { setTimeout(r, tries < 4 ? 250 : 700); });
            tries += 1;
            var st = null;
            try { st = await api('GET', statusPath + id + '/test-connection/status' + (taskId ? '?task_id=' + encodeURIComponent(taskId) : '')); } catch (e) {}
            if (!st) continue;
            if (!st.pending) {
              toast(label + ': ' + st.state + ' — ' + st.message + (st.simulated ? ' (симулятор)' : ''), st.state === 'online' ? 'ok' : 'bad');
              openHouse(houseId);
              return;
            }
          }
          toast(label + ': проверка выполняется, обновите карточку позже', '');
          openHouse(houseId);
        } catch (e) { toast(e.message, 'bad'); }
      }
      $$('[data-test-ctrl]', box).forEach(function (b) { b.addEventListener('click', function () { runBgTest(id, '/admin/access-controllers/' + b.dataset.testCtrl + '/test-connection', '/admin/access-controllers/', b.dataset.testCtrl, 'Контроллер'); }); });
      $$('[data-test-cam]', box).forEach(function (b) { b.addEventListener('click', function () { runBgTest(id, '/admin/cameras/' + b.dataset.testCam + '/test-connection', '/admin/cameras/', b.dataset.testCam, 'Камера'); }); });
      // inline save buttons for child tables
      $$('[data-save-child]', box).forEach(function (btn) {
        btn.addEventListener('click', async function () {
          var kind = btn.dataset.saveChild, code = btn.dataset.code, path = btn.dataset.path;
          var tr = btn.closest('tr'); var body = {};
          $$('input,select', tr).forEach(function (inp) {
            var f = inp.dataset.k; if (!f) return; var v = inp.value.trim();
            if (inp.type === 'number') body[f] = v === '' ? null : Number(v);
            else if (inp.tagName === 'SELECT' && (v === 'true' || v === 'false')) body[f] = v === 'true';
            else if (f === 'remote_open_window_start' || f === 'remote_open_window_end') body[f] = v === '' ? null : v;
            else body[f] = v;
          });
          if (path === '/access-points') {
            // Окно удалённого открытия задаётся парой: границы либо обе пустые, либо обе заполнены.
            var ws = body.remote_open_window_start, we = body.remote_open_window_end;
            if ((ws == null) !== (we == null)) { toast('Укажите обе границы окна удалённого открытия (ЧЧ:ММ) или оставьте обе пустыми', 'bad'); return; }
            if (ws == null && we == null) { delete body.remote_open_window_start; delete body.remote_open_window_end; }
          }
          try {
            if (path) await api('PATCH', '/admin/boiler-houses/' + id + path + '/' + encodeURIComponent(code), body, { headers: { 'If-Match': '"' + h.version + '"' } });
            else await api('PATCH', '/admin/boiler-houses/' + id + '/' + kind + '/' + encodeURIComponent(code), body, { headers: { 'If-Match': '"' + h.version + '"' } });
            toast('Сохранено', 'ok'); openHouse(id);
          } catch (e) { toast(e.message, 'bad'); }
        });
      });
    } catch (e) { box.innerHTML = '<div class="err">' + esc(e.message) + '</div>'; }
  }
  function dynTable(title, rows, cols, labels, path) {
    if (!rows.length) return '<div class="detail-card"><h4>' + esc(title) + '</h4><span class="muted">Нет записей</span></div>';
    var html = '<div class="detail-card"><h4>' + esc(title) + '</h4><div class="table-wrap" style="border:0"><table><thead><tr>' + cols.map(function (c) { return '<th>' + esc(labels[c] || c) + '</th>'; }).join('') + '<th></th></tr></thead><tbody>';
    rows.forEach(function (r) {
      html += '<tr>' + cols.map(function (c) {
        var v = r[c];
        var editable = typeof v !== 'boolean' && !['connection_state', 'lock_state', 'door_state', 'simulated'].includes(c);
        if (c === 'remote_open_enabled' || c === 'remote_open_blocked') return '<td><select data-k="' + c + '"><option value="true"' + (v ? ' selected' : '') + '>да</option><option value="false"' + (!v ? ' selected' : '') + '>нет</option></select></td>';
        if (c === 'remote_open_window_start' || c === 'remote_open_window_end') return '<td><input data-k="' + c + '" value="' + esc(v || '') + '" placeholder="ЧЧ:ММ" maxlength="5" style="min-width:64px"></td>';
        if (editable && !(c === 'code')) return '<td><input data-k="' + c + '" value="' + esc(v == null ? '' : v) + '"' + (typeof v === 'number' ? ' type="number" step="any"' : '') + ' style="min-width:90px"></td>';
        return '<td>' + esc(v == null ? '—' : String(v)) + (c === 'protocol' ? '' : '') + '</td>';
      }).join('') + '<td><button class="btn sm" data-save-child="' + (path === '/parameters' ? 'parameters' : (path === '/access-points' ? 'access-points' : 'cameras')) + '" data-code="' + esc(r.code) + '"' + (path ? ' data-path="' + path + '"' : '') + '>Сохранить</button></td></tr>';
    });
    return html + '</tbody></table></div></div>';
  }

  // ---------- FULL HOUSE CREATION FORM ----------
  var dynTemplates = {
    boilers: function () { return '<label>Код<input data-k="code" value="B0' + ($$('[data-kind="boilers"] .dyn-row').length + 1) + '"></label><label>Название<input data-k="name" value="Котёл №' + ($$('[data-kind="boilers"] .dyn-row').length + 1) + '"></label><label>Модель<input data-k="model" value="Указать модель"></label><label>Серийный номер<input data-k="serial_number" value="SN-00' + ($$('[data-kind="boilers"] .dyn-row').length + 1) + '"></label><label>Мощность тепл., МВт<input data-k="nominal_thermal_power_mw" type="number" step="any" value="2.5"></label><label>Мощность эл., кВт<input data-k="nominal_electric_power_kw" type="number" step="any" value="45"></label><label>Доля нагрузки<input data-k="load_share" type="number" step="any" value="0"></label>'; },
    parameters: function () { return '<label>Код<input data-k="code" value=""></label><label>Название<input data-k="name" value=""></label><label>Ед.<input data-k="unit" value=""></label><label>Тег источника<input data-k="source_tag" value=""></label><label>min<input data-k="min_value" type="number" step="any"></label><label>warn_low<input data-k="warn_low" type="number" step="any"></label><label>warn_high<input data-k="warn_high" type="number" step="any"></label><label>alarm_low<input data-k="alarm_low" type="number" step="any"></label><label>alarm_high<input data-k="alarm_high" type="number" step="any"></label><label>max<input data-k="max_value" type="number" step="any"></label><label>base<input data-k="base_value" type="number" step="any" value="0"></label><label>Котёл (код)<input data-k="boiler_code" value=""></label><label>Порядок<input data-k="sort_order" type="number" step="1" value="10"></label>'; },
    cameras: function () { return '<label>Код<input data-k="code" value="CAM-0' + ($$('[data-kind="cameras"] .dyn-row').length + 1) + '"></label><label>Название<input data-k="name" value="Камера"></label><label>Расположение<input data-k="location" value="Котельный зал"></label><label>Протокол<select data-k="protocol"><option>rtsp</option><option>onvif</option><option>hls</option><option>webrtc</option><option>simulator</option></select></label><label>URL<input data-k="url" value="rtsp://192.168.10.51:554/Streaming/Channels/101"></label><label>Логин<input data-k="username" value="CHANGE_ME"></label><label>Пароль<input data-k="password" type="password" value="CHANGE_ME"></label><label>Порядок<input data-k="sort_order" type="number" step="1" value="10"></label>'; },
    access_points: function () { return '<label>Код<input data-k="code" value="KP' + ($$('[data-kind="access_points"] .dyn-row').length + 1) + '"></label><label>Название<input data-k="name" value="КПП · вход"></label><label>Тип<select data-k="kind"><option value="turnstile">turnstile</option><option value="door">door</option><option value="gate">gate</option></select></label><label>Расположение<input data-k="location" value="Центральный вход"></label><label>Удал. открытие<select data-k="remote_open_enabled"><option value="true">да</option><option value="false">нет</option></select></label><label>Сек. открытия<input data-k="default_open_seconds" type="number" min="1" max="30" value="5"></label><label>Группа доступа<input data-k="access_group" value="" maxlength="64"></label><label>Запрет удал. открытия<select data-k="remote_open_blocked"><option value="false">нет</option><option value="true">да</option></select></label><label>Окно с (ЧЧ:ММ)<input data-k="remote_open_window_start" value="" placeholder=""></label><label>Окно до (ЧЧ:ММ)<input data-k="remote_open_window_end" value="" placeholder=""></label>'; },
  };
  function addDynRow(kind) {
    var box = $('.dyn[data-kind="' + kind + '"] .dyn-list');
    var row = document.createElement('div'); row.className = 'dyn-row';
    row.innerHTML = dynTemplates[kind]() + '<button type="button" class="btn sm danger rm">✕</button>';
    row.querySelector('.rm').addEventListener('click', function () { row.remove(); });
    box.appendChild(row);
  }
  $$('.dyn[data-kind]').forEach(function (dyn) {
    var kind = dyn.dataset.kind;
    if (kind === 'skud' || kind === 'turbine') return;
    dyn.querySelector('[data-add]').addEventListener('click', function () { addDynRow(kind); });
  });
  function parseNumOrNull(v, integer) { if (v === '' || v == null) return null; var n = Number(v); if (Number.isNaN(n)) return null; return integer ? Math.trunc(n) : n; }
  function collectRows(kind) {
    return $$('.dyn[data-kind="' + kind + '"] .dyn-row').map(function (row) {
      var o = {};
      $$('[data-k]', row).forEach(function (inp) {
        var k = inp.dataset.k, v = inp.value.trim();
        o[k] = v;
      });
      return o;
    });
  }
  function applyParamPreset() {
    var types = [
      ['gas_pressure', 'Давление газа', 'кПа', 2, 1.0, 1.7, 3.4, 1.4, 3.8, 4.4, 2.48, 10, null],
      ['boiler_pressure', 'Давление в котле', 'МПа', 2, 0.25, 0.40, 0.85, 0.30, 0.95, 1.05, 0.62, 20, 'B01'],
      ['supply_temp', 'Температура подачи', '°C', 1, 65, 80, 110, 70, 115, 125, 94.2, 30, null],
      ['return_temp', 'Температура обратки', '°C', 1, 35, 48, 72, 42, 76, 85, 60.8, 40, null],
      ['flow', 'Расход воды', 'т/ч', 1, 60, 95, 180, 80, 190, 210, 142, 50, null],
      ['water_level', 'Уровень воды в котле', '%', 0, 15, 33, 76, 25, 82, 95, 56, 60, 'B01'],
      ['draft', 'Разрежение в топке', 'Па', 0, -90, -68, -20, -76, -12, 0, -42, 70, 'B01'],
      ['flue_temp', 'Температура уходящих газов', '°C', 0, 90, 110, 180, 95, 195, 215, 148, 80, 'B01'],
      // Глобальный параметр учёта: расход газа по счётчику ПЛК (м³/ч) — без аварийных порогов, для учёта в «Энергии».
      ['gas_flow', 'Расход газа', 'м³/ч', 1, 0, 0, 5000, 0, 5000, 5000, 1500, 90, null],
    ];
    var code = ($('#house-form [name="code"]').value || 'KT').trim().replace(/[^A-Za-z0-9]/g, '');
    var box = $('.dyn[data-kind="parameters"] .dyn-list'); box.innerHTML = '';
    types.forEach(function (t) {
      addDynRow('parameters');
      var row = box.lastElementChild;
      var vals = { code: t[0], name: t[1], unit: t[2], source_tag: code + '.' + t[0].toUpperCase(), min_value: t[4], warn_low: t[5], warn_high: t[6], alarm_low: t[7], alarm_high: t[8], max_value: t[9], base_value: t[10], sort_order: t[11], boiler_code: t[12] || '', decimals: t[3] };
      $$('[data-k]', row).forEach(function (inp) { if (vals[inp.dataset.k] !== undefined && vals[inp.dataset.k] !== null) inp.value = vals[inp.dataset.k]; });
    });
  }
  $('[data-preset-params]').addEventListener('click', applyParamPreset);
  $('#skud-enabled').addEventListener('change', function () { $('#skud-body').style.display = this.checked ? '' : 'none'; });
  $('#turbine-enabled').addEventListener('change', function () { $('#turbine-body').classList.toggle('hidden', !this.checked); });

  function openHouseModal() {
    hideErr($('#house-err'));
    var f = $('#house-form'); f.reset();
    $$('.dyn-row', f).forEach(function (r) { r.remove(); });
    $('#skud-body').style.display = ''; $('#turbine-body').classList.add('hidden');
    addDynRow('boilers'); addDynRow('boilers'); addDynRow('cameras'); addDynRow('cameras'); addDynRow('access_points');
    var rows = $$('.dyn[data-kind="boilers"] .dyn-row'); rows[0].querySelector('[data-k="load_share"]').value = '0.56'; rows[1].querySelector('[data-k="load_share"]').value = '0.44';
    $('#house-modal').classList.remove('hidden');
  }
  $('#house-new').addEventListener('click', openHouseModal);

  function buildFullPayload() {
    var f = $('#house-form');
    function gv(name) { var el = f.querySelector('[name="' + name + '"]'); return el ? el.value.trim() : ''; }
    var payload = {
      code: gv('code'), name: gv('name'), short_name: gv('short_name'), address: gv('address'),
      latitude: parseNumOrNull(gv('latitude')), longitude: parseNumOrNull(gv('longitude')),
      map_x: parseNumOrNull(gv('map_x')), map_y: parseNumOrNull(gv('map_y')), timezone: gv('timezone') || 'Asia/Yekaterinburg',
      description: gv('description') || null,
      boilers: collectRows('boilers').map(function (r) {
        return { code: r.code, name: r.name, model: r.model || null, serial_number: r.serial_number || null, nominal_thermal_power_mw: parseNumOrNull(r.nominal_thermal_power_mw) || 0, nominal_electric_power_kw: parseNumOrNull(r.nominal_electric_power_kw) || 0, load_share: parseNumOrNull(r.load_share) || 0 };
      }),
      parameters: collectRows('parameters').map(function (r, i) {
        return { code: r.code, name: r.name, unit: r.unit || '', data_type: 'number', decimals: 1, source_tag: r.source_tag, min_value: parseNumOrNull(r.min_value), max_value: parseNumOrNull(r.max_value), warn_low: parseNumOrNull(r.warn_low), warn_high: parseNumOrNull(r.warn_high), alarm_low: parseNumOrNull(r.alarm_low), alarm_high: parseNumOrNull(r.alarm_high), base_value: parseNumOrNull(r.base_value) || 0, boiler_code: r.boiler_code || null, sort_order: parseNumOrNull(r.sort_order, true) || (i + 1) * 10 };
      }),
      cameras: collectRows('cameras').map(function (r, i) {
        return { code: r.code, name: r.name, location: r.location || '', protocol: r.protocol || 'rtsp', connection: { url: r.url, username: r.username || null, password: r.password || null }, sort_order: parseNumOrNull(r.sort_order, true) || (i + 1) * 10 };
      }),
      skud: null, turbine: null,
    };
    if ($('#skud-enabled').checked) {
      payload.skud = {
        controller: { code: gv('ctrl_code'), name: gv('ctrl_name'), vendor: gv('ctrl_vendor'), adapter_type: gv('ctrl_adapter') || 'simulator', connection: { base_url: gv('ctrl_url'), username: gv('ctrl_user') || null, password: gv('ctrl_password') || null } },
        access_points: collectRows('access_points').map(function (r) {
          return { code: r.code, name: r.name, kind: r.kind || 'door', location: r.location || '', remote_open_enabled: r.remote_open_enabled === 'true', default_open_seconds: parseNumOrNull(r.default_open_seconds, true) || 5 };
        }),
      };
    }
    if ($('#turbine-enabled').checked) {
      payload.turbine = { code: gv('turbine_code'), name: gv('turbine_name'), rated_power_kw: parseNumOrNull(gv('turbine_power')) || 0, state: gv('turbine_state') || 'reserve' };
    }
    return payload;
  }
  $('#house-form').addEventListener('submit', async function (ev) {
    ev.preventDefault(); hideErr($('#house-err'));
    var payload = buildFullPayload();
    try {
      var res = await api('POST', '/admin/boiler-houses/full', payload);
      $('#house-modal').classList.add('hidden');
      toast('Котельная ' + res.code + ' создана: котлов ' + res.boilers.length + ', параметров ' + res.parameters.length + ', камер ' + res.cameras.length + ', точек доступа ' + res.access_points.length + (res.warnings && res.warnings.length ? ' · ' + res.warnings.join(' ') : ''), 'ok');
      loadHouses();
    } catch (e) { showErr($('#house-err'), e); }
  });

  $$('[data-close]').forEach(function (b) { b.addEventListener('click', function () { b.closest('.modal').classList.add('hidden'); }); });

  // ---------- Boot & self password change ----------
  function openAdminPwdModal(mandatory) {
    hideErr($('#ap-err'));
    $('#ap-current').value = '';
    $('#ap-new').value = '';
    $('#ap-new2').value = '';
    var closeBtn = $('#pwd-modal [data-close]');
    if (closeBtn) closeBtn.style.display = mandatory ? 'none' : '';
    $('#pwd-modal').classList.remove('hidden');
    $('#ap-current').focus();
  }
  if ($('#change-pwd-btn')) $('#change-pwd-btn').addEventListener('click', function () { openAdminPwdModal(false); });
  if ($('#pwd-form')) $('#pwd-form').addEventListener('submit', async function (ev) {
    ev.preventDefault(); hideErr($('#ap-err'));
    var cur = $('#ap-current').value, np = $('#ap-new').value, np2 = $('#ap-new2').value;
    if (np.length < 8) { showErr($('#ap-err'), { message: 'Новый пароль должен содержать не менее 8 символов' }); return; }
    if (np !== np2) { showErr($('#ap-err'), { message: 'Введённые новые пароли не совпадают' }); return; }
    if (np === cur) { showErr($('#ap-err'), { message: 'Новый пароль должен отличаться от текущего' }); return; }
    try {
      await api('POST', '/auth/admin/change-password', { current_password: cur, new_password: np });
      token = null;
      toast('Пароль изменён. Выполните вход с новым паролем.', 'ok');
      setTimeout(function () { location.href = '/admin/login'; }, 600);
    } catch (e) { showErr($('#ap-err'), e); }
  });

  $('#logout').addEventListener('click', async function () {
    try { await fetch(API + '/auth/admin/logout', { method: 'POST', credentials: 'same-origin', headers: token ? { 'Authorization': 'Bearer ' + token } : {} }); } catch (e) {}
    token = null; location.href = '/admin/login';
  });

  async function boot() {
    var ok = await refreshAccess();
    if (!ok) { location.href = '/admin/login'; return; }
    $('#who').textContent = (me.full_name || me.login) + ' · ' + me.role;
    if (me && me.must_change_password) {
      openAdminPwdModal(true);
      return;
    }
    loadUsers();
  }
  boot();
})();

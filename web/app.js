/* ==================== 核心状态、工具函数与模式切换 ==================== */

      let allAreas = [];
      let selectedAliases = [];
      let savedAccounts = [];
      let activeUsername = '';
      let editingAccountIndex = null;
      let currentCampus = 'nanhu';
      let currentTargetTs = null;
      let lastStatus = 'idle';

      function fmtDate(d) {
        return `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, '0')}-${String(d.getDate()).padStart(2, '0')}`;
      }
      function todayStr() {
        return fmtDate(new Date());
      }
      function tomorrowStr() {
        const d = new Date();
        d.setDate(d.getDate() + 1);
        return fmtDate(d);
      }

      function escapeHtml(s) {
        return String(s == null ? '' : s)
          .replace(/&/g, '&amp;')
          .replace(/</g, '&lt;')
          .replace(/>/g, '&gt;')
          .replace(/"/g, '&quot;');
      }

      // 生成可安全嵌入双引号 onclick 属性的 JS 字符串参数表达式
      function encodedArg(value) {
        const encoded = encodeURIComponent(String(value == null ? '' : value)).replace(
          /'/g,
          '%27'
        );
        return `decodeURIComponent('${encoded}')`;
      }

      function showToast(msg) {
        const el = document.getElementById('toast');
        el.textContent = msg;
        el.classList.add('show');
        clearTimeout(el._t);
        el._t = setTimeout(() => el.classList.remove('show'), 2800);
      }

      function playSuccessChime() {
        try {
          const ctx = new (window.AudioContext || window.webkitAudioContext)();
          [523.25, 659.25, 783.99].forEach((freq, idx) => {
            const osc = ctx.createOscillator();
            const gain = ctx.createGain();
            osc.type = 'sine';
            osc.frequency.value = freq;
            gain.gain.setValueAtTime(0.08, ctx.currentTime + idx * 0.12);
            gain.gain.exponentialRampToValueAtTime(
              0.001,
              ctx.currentTime + idx * 0.12 + 0.28
            );
            osc.connect(gain);
            gain.connect(ctx.destination);
            osc.start(ctx.currentTime + idx * 0.12);
            osc.stop(ctx.currentTime + idx * 0.12 + 0.3);
          });
        } catch (_) {}
      }

      let currentMode = 'snipe';

      function switchMode(mode) {
        currentMode = mode || 'snipe';
        const tabs = { snipe: 'tabSnipe', book: 'tabBook', watch: 'tabWatch' };
        const panels = {
          snipe: 'panelSnipe',
          book: 'panelBook',
          watch: 'panelWatch',
        };
        Object.keys(tabs).forEach((m) => {
          const tab = document.getElementById(tabs[m]);
          const panel = document.getElementById(panels[m]);
          if (tab) tab.classList.toggle('active', m === currentMode);
          if (panel) panel.style.display = m === currentMode ? 'block' : 'none';
        });
      }

      function applySnipePreset(name) {
        ['spStd', 'spFast'].forEach((id) =>
          document.getElementById(id).classList.remove('active')
        );
        if (name === 'std') {
          document.getElementById('spStd').classList.add('active');
          document.getElementById('seatTimeoutInput').value = 2;
          document.getElementById('totalDurationInput').value = 120;
          document.getElementById('intervalInput').value = 0.05;
          document.getElementById('reqTimeoutInput').value = 2;
        } else {
          document.getElementById('spFast').classList.add('active');
          document.getElementById('seatTimeoutInput').value = 3;
          document.getElementById('totalDurationInput').value = 120;
          document.getElementById('intervalInput').value = 0.1;
          document.getElementById('reqTimeoutInput').value = 2.5;
        }
      }

      function populateTimeSelects(includeNow) {
        const startSel = document.getElementById('startSelect');
        const endSel = document.getElementById('endSelect');
        const prevStart = startSel.value;
        const prevEnd = endSel.value || '22:00';

        startSel.innerHTML = '';
        if (includeNow) {
          const opt = document.createElement('option');
          opt.value = 'now';
          opt.textContent = '现在 (now)';
          startSel.appendChild(opt);
        }
        for (let m = 450; m <= 1290; m += 30) {
          const label = `${String(Math.floor(m / 60)).padStart(2, '0')}:${String(m % 60).padStart(2, '0')}`;
          const opt = document.createElement('option');
          opt.value = label;
          opt.textContent = label;
          startSel.appendChild(opt);
        }
        endSel.innerHTML = '';
        for (let m = 480; m <= 1320; m += 30) {
          const label = `${String(Math.floor(m / 60)).padStart(2, '0')}:${String(m % 60).padStart(2, '0')}`;
          const opt = document.createElement('option');
          opt.value = label;
          opt.textContent = label;
          endSel.appendChild(opt);
        }

        startSel.value =
          prevStart && [...startSel.options].some((o) => o.value === prevStart)
            ? prevStart
            : includeNow
              ? 'now'
              : '08:00';
        endSel.value = [...endSel.options].some((o) => o.value === prevEnd)
          ? prevEnd
          : '22:00';
      }

      function parseHHMM(s) {
        const m = /^(\d{1,2}):(\d{2})$/.exec(String(s || ''));
        return m ? parseInt(m[1], 10) * 60 + parseInt(m[2], 10) : null;
      }

      function updateDurationHint() {
        const start = document.getElementById('startSelect').value;
        const end = document.getElementById('endSelect').value;
        const hint = document.getElementById('durationHint');
        if (!hint) return;
        if (start === 'now') {
          hint.textContent = '预约时长：从现在起至所选结束时间';
          hint.style.color = '';
        } else {
          const a = parseHHMM(start),
            b = parseHHMM(end);
          if (a !== null && b !== null && b > a) {
            const mins = b - a;
            const h = Math.floor(mins / 60),
              m = mins % 60;
            hint.textContent = `预约时长：${h} 小时${m ? ' ' + m + ' 分钟' : ''}（${mins} 分钟）`;
            hint.style.color = mins > 870 ? 'var(--red)' : '';
          } else {
            hint.textContent = '预约时长：结束时间需晚于开始时间';
            hint.style.color = 'var(--red)';
          }
        }
      }

      function clearPresetActive() {
        document
          .querySelectorAll('.preset-row .preset-pill')
          .forEach((btn) => btn.classList.remove('active'));
      }

      function onTimeChange() {
        clearPresetActive();
        updateDurationHint();
        loadAreas();
      }

      function setDateMode(mode) {
        const dateInput = document.getElementById('dateInput');
        const isToday = mode === 'today';
        dateInput.value = isToday ? todayStr() : tomorrowStr();
        document
          .getElementById('pillToday')
          .classList.toggle('active', isToday);
        document
          .getElementById('pillTomorrow')
          .classList.toggle('active', !isToday);
        populateTimeSelects(isToday);
        document.getElementById('startSelect').value = isToday
          ? 'now'
          : '08:00';
        clearPresetActive();
        updateDurationHint();
        loadAreas();
      }

      function onCustomDateChange() {
        const val = document.getElementById('dateInput').value;
        const isToday = val === todayStr();
        document
          .getElementById('pillToday')
          .classList.toggle('active', isToday);
        document
          .getElementById('pillTomorrow')
          .classList.toggle('active', val === tomorrowStr());
        populateTimeSelects(isToday);
        clearPresetActive();
        updateDurationHint();
        loadAreas();
      }

      function nextHalfHourLabel() {
        const now = new Date();
        let slot = Math.ceil((now.getHours() * 60 + now.getMinutes()) / 30) * 30;
        if (slot < 450) slot = 450;
        if (slot > 1290) slot = 1290;
        return `${String(Math.floor(slot / 60)).padStart(2, '0')}:${String(slot % 60).padStart(2, '0')}`;
      }

      function applyPreset(start, end) {
        const dateVal = document.getElementById('dateInput').value;
        const isToday = dateVal === todayStr();
        // 快捷时段只设置时间，不修改当前选择的日期
        populateTimeSelects(isToday);
        let resolvedStart = start;
        if (start === 'now' && !isToday) {
          resolvedStart = nextHalfHourLabel();
        }
        const startSel = document.getElementById('startSelect');
        const endSel = document.getElementById('endSelect');
        if (![...startSel.options].some((o) => o.value === resolvedStart)) {
          resolvedStart = isToday ? 'now' : '08:00';
        }
        startSel.value = resolvedStart;
        endSel.value = end;
        document.querySelectorAll('.preset-row .preset-pill').forEach((btn) => {
          btn.classList.toggle(
            'active',
            btn.dataset.presetStart === start && btn.dataset.presetEnd === end
          );
        });
        updateDurationHint();
        loadAreas();
      }


/* ==================== 区域选择、楼层导航与空位抽屉 ==================== */

      function toggleArea(alias) {
        const idx = selectedAliases.indexOf(alias);
        if (idx >= 0) selectedAliases.splice(idx, 1);
        else selectedAliases.push(alias);
        renderAreas();
      }

      function clearSelectedAreas() {
        selectedAliases = [];
        renderAreas();
      }

      function switchCampus(campus) {
        currentCampus = campus;
        document
          .getElementById('campusNanhu')
          .classList.toggle('active', campus === 'nanhu');
        document
          .getElementById('campusMain')
          .classList.toggle('active', campus === 'main');
        document
          .getElementById('campusAll')
          .classList.toggle('active', campus === 'all');
        renderAreas();
      }

      function renderPriorityQueue() {
        const bar = document.getElementById('priorityQueueBar');
        if (!selectedAliases.length) {
          bar.innerHTML =
            '<span style="color:var(--muted);">已选优先级：暂未选择（请点击下方区域卡片）</span>';
          return;
        }
        const byAlias = Object.fromEntries(allAreas.map((a) => [a.alias, a]));
        const chips = selectedAliases
          .map((alias, idx) => {
            const area = byAlias[alias];
            let label = alias;
            if (area) {
              const prefix = area.campus === 'main' ? '主馆·' : '南湖·';
              label =
                prefix + area.name.replace('南湖分馆', '').replace('南湖', '');
            }
            return `<span class="queue-chip">${idx + 1}. ${escapeHtml(label)} <button onclick="toggleArea(${encodedArg(alias)})" title="移除">×</button></span>`;
          })
          .join('<span style="color:#94a3b8;">→</span>');
        bar.innerHTML = `<span style="color:var(--muted);">已选优先级：</span>${chips}`;
      }

      function renderAreas() {
        renderPriorityQueue();
        const box = document.getElementById('areasContainer');
        const visibleAreas =
          currentCampus === 'all'
            ? allAreas
            : allAreas.filter((a) => (a.campus || 'nanhu') === currentCampus);
        if (!visibleAreas.length) {
          box.innerHTML = '<div class="hint">暂无区域数据</div>';
          renderFloorNav([], []);
          return;
        }
        const floors = [];
        for (const a of visibleAreas) {
          if (!floors.includes(a.floor)) floors.push(a.floor);
        }
        let html = '';
        floors.forEach((fl, flIdx) => {
          const list = visibleAreas.filter((a) => a.floor === fl);
          if (!list.length) return;
          html += `<div class="floor-group" data-floor-index="${flIdx}"><div class="floor-label">${escapeHtml(fl)}</div><div class="area-grid">`;
          for (const a of list) {
            const prio = selectedAliases.indexOf(a.alias);
            const isSel = prio >= 0;
            const freeVal = a.seat_free !== undefined ? a.seat_free : '-';
            const freeNum = typeof freeVal === 'number' ? freeVal : 0;
            const pct = a.seat_total
              ? Math.min(100, Math.round((freeNum / a.seat_total) * 100))
              : 0;
            const freeCls = freeNum > 0 ? 'ok' : 'zero';
            html += `
            <div class="area-card ${isSel ? 'selected' : ''}" onclick="toggleArea(${encodedArg(a.alias)})">
              <div class="area-top">
                <span class="area-name">${escapeHtml(a.name)}</span>
                ${isSel ? `<span class="priority-badge">优先 #${prio + 1}</span>` : ''}
              </div>
              <div class="occ-bar"><div class="occ-fill" style="width:${pct}%;"></div></div>
              <div class="area-meta">
                <span class="free-badge ${freeCls}">空闲 ${freeVal} / ${a.seat_total}</span>
                <button class="btn btn-sm" onclick="event.stopPropagation(); openSeatDrawer(${encodedArg(a.room_id)}, ${encodedArg(a.name)})">看座位号</button>
              </div>
            </div>
          `;
          }
          html += '</div></div>';
        });
        box.innerHTML = html;
        renderFloorNav(floors, visibleAreas);
      }

      let floorList = [];
      let activeFloorIndex = 0;

      function floorShortLabel(floor, campus) {
        const m = String(floor || '').match(/([一二三四五六七八九十]+楼)/);
        const short = m ? m[1] : String(floor || '');
        if (currentCampus === 'all')
          return `${campus === 'main' ? '本部' : '南湖'}·${short}`;
        return short;
      }

      function updateFloorNavActive() {
        const nav = document.getElementById('floorNav');
        if (!nav) return;
        nav.querySelectorAll('.floor-btn').forEach((btn, i) => {
          btn.classList.toggle('active', i === activeFloorIndex);
        });
      }

      function renderFloorNav(floors, visibleAreas) {
        const nav = document.getElementById('floorNav');
        if (!nav) return;
        floorList = (floors || []).slice();
        if (!floorList.length) {
          nav.innerHTML = '';
          return;
        }
        activeFloorIndex = 0;
        nav.innerHTML = floorList
          .map((fl, i) => {
            const sample = visibleAreas.find((a) => a.floor === fl);
            return `<button type="button" class="floor-btn ${i === 0 ? 'active' : ''}" onclick="jumpToFloor(${i})">${escapeHtml(floorShortLabel(fl, sample ? sample.campus : 'nanhu'))}</button>`;
          })
          .join('');
      }

      function jumpToFloor(idx) {
        const box = document.getElementById('areasContainer');
        const group = box.querySelector(
          `.floor-group[data-floor-index="${idx}"]`
        );
        if (!group) return;
        activeFloorIndex = idx;
        updateFloorNavActive();
        const top =
          group.getBoundingClientRect().top -
          box.getBoundingClientRect().top +
          box.scrollTop -
          4;
        box.scrollTo({ top: Math.max(0, top), behavior: 'smooth' });
      }

      let drawerSeats = [];
      let drawerAreaName = '';

      function getSeatPickTarget() {
        const sel = document.getElementById('seatPickTargetSelect');
        const value = sel ? sel.value : 'global:preferred_seats';
        if (value.startsWith('global:')) {
          return { type: 'global', field: value.slice(7) };
        }
        const parts = value.split(':');
        if (parts.length >= 3 && parts[0] === 'account') {
          return {
            type: 'account',
            username: decodeURIComponent(parts[1]),
            field: parts.slice(2).join(':'),
          };
        }
        return { type: 'global', field: 'preferred_seats' };
      }

      function getSeatPickTargetLists() {
        const target = getSeatPickTarget();
        if (target.type === 'account') {
          const acc = findSavedAccount(target.username);
          return {
            target,
            acc,
            preferred: (acc && acc.preferred_seats) || [],
            excluded: (acc && acc.excluded_seats) || [],
          };
        }
        return {
          target,
          acc: null,
          preferred: splitSeatCodes(document.getElementById('preferInput').value),
          excluded: splitSeatCodes(document.getElementById('excludeInput').value),
        };
      }

      function renderSeatChips() {
        const chips = document.getElementById('seatChips');
        const onlyFree = document.getElementById('onlyFreeSeatsCheck').checked;
        const list = onlyFree ? drawerSeats.filter((s) => s.free) : drawerSeats;
        if (!drawerSeats.length) {
          chips.innerHTML = '<span class="hint">该时间段暂无座位数据</span>';
          return;
        }
        if (!list.length) {
          chips.innerHTML = '<span class="hint">该时间段暂无空闲座位</span>';
          return;
        }
        const { preferred, excluded } = getSeatPickTargetLists();
        chips.innerHTML = list
          .map((s) => {
            const inPref = preferred.includes(s.label);
            const inExcl = excluded.includes(s.label);
            const stateClass = inPref
              ? ' in-pref'
              : inExcl
                ? ' in-excl'
                : '';
            const stateTitle = inPref
              ? '已在当前目标优先列表（点击移除）'
              : inExcl
                ? '已在当前目标排除列表（点击移除）'
                : '点击加入当前目标列表';
            return `<button class="seat-chip ${s.free ? '' : 'taken'}${stateClass}" title="${s.free ? '空闲' : '已占用'} · ${stateTitle}" onclick="onSeatChipClick(${encodedArg(s.label)})">${escapeHtml(s.label)}</button>`;
          })
          .join('');
      }

      function renderSeatPickTargetOptions() {
        const sel = document.getElementById('seatPickTargetSelect');
        if (!sel) return;
        const cur = sel.value || 'global:preferred_seats';
        let html =
          '<option value="global:preferred_seats">全局 · 优先</option>' +
          '<option value="global:excluded_seats">全局 · 排除</option>';
        savedAccounts.forEach((a) => {
          const display =
            a.label && a.label !== a.username
              ? `${a.label} (${a.username})`
              : a.username;
          const key = encodeURIComponent(a.username);
          html += `<optgroup label="${escapeHtml(display)}">
            <option value="account:${key}:preferred_seats">${escapeHtml(display)} · 优先</option>
            <option value="account:${key}:excluded_seats">${escapeHtml(display)} · 排除</option>
          </optgroup>`;
        });
        sel.innerHTML = html;
        if (Array.from(sel.options).some((o) => o.value === cur)) {
          sel.value = cur;
        }
        renderSeatChips();
      }

      async function openSeatDrawer(roomId, areaName) {
        const drawer = document.getElementById('seatDrawer');
        const title = document.getElementById('seatDrawerTitle');
        const chips = document.getElementById('seatChips');
        drawerSeats = [];
        drawerAreaName = areaName;
        title.textContent = `${areaName} · 查询中...`;
        chips.innerHTML = '';
        drawer.classList.add('open');

        const date = document.getElementById('dateInput').value;
        const start = document.getElementById('startSelect').value;
        const end = document.getElementById('endSelect').value;
        try {
          const res = await fetch(
            `/api/seats?room_id=${encodeURIComponent(roomId)}&date=${encodeURIComponent(date)}&start=${encodeURIComponent(start)}&end=${encodeURIComponent(end)}`
          );
          const data = await res.json();
          if (!data.ok) throw new Error(data.error);
          drawerSeats = (data.seats || []).map((s) => ({
            id: s.id,
            label: s.label,
            free: s.free !== false,
          }));
          const total = data.total != null ? data.total : drawerSeats.length;
          const freeCount =
            data.free_count != null
              ? data.free_count
              : drawerSeats.filter((s) => s.free).length;
          title.textContent = `${areaName} · 共 ${total} 座，空闲 ${freeCount} 个`;
          renderSeatChips();
        } catch (e) {
          title.textContent = `${areaName} · 查询失败`;
          chips.innerHTML = `<span class="hint" style="color:var(--red);">${escapeHtml(e.message)}</span>`;
        }
      }

      function closeSeatDrawer() {
        document.getElementById('seatDrawer').classList.remove('open');
      }


/* ==================== 多账户管理与座位偏好自动保存 ==================== */

      function splitSeatCodes(value) {
        return String(value || '')
          .split(/[,，\s]+/)
          .map((s) => s.trim())
          .filter(Boolean);
      }

      function normalizeAccounts(list) {
        return (list || []).map((a) => ({
          username: a.username || '',
          password: a.password || '',
          label: a.label || a.username || '',
          enabled: a.enabled !== false,
          preferred_seats: Array.isArray(a.preferred_seats)
            ? a.preferred_seats.slice()
            : [],
          excluded_seats: Array.isArray(a.excluded_seats)
            ? a.excluded_seats.slice()
            : [],
        }));
      }

      function findSavedAccount(username) {
        return savedAccounts.find((a) => a.username === username) || null;
      }

      function applyGlobalPrefsToInputs(cfg) {
        const pref =
          cfg && Array.isArray(cfg.global_preferred_seats)
            ? cfg.global_preferred_seats
            : [];
        const excl =
          cfg && Array.isArray(cfg.global_excluded_seats)
            ? cfg.global_excluded_seats
            : [];
        document.getElementById('preferInput').value = pref.join(', ');
        document.getElementById('excludeInput').value = excl.join(', ');
      }

      let prefsSaveTimer = null;
      const accountPrefsTimers = {};

      function setAccountPrefsHint(username, text) {
        document.querySelectorAll('.acct-pref-hint').forEach((el) => {
          if (el.dataset.username === username) el.textContent = text;
        });
      }

      function onAccountPrefsInput(idx, field, value) {
        const acc = savedAccounts[idx];
        if (!acc) return;
        const list = splitSeatCodes(value);
        acc[field] = list.slice();
        setAccountPrefsHint(acc.username, '保存中...');
        scheduleAccountPrefsSave(acc.username);
      }

      function scheduleAccountPrefsSave(username) {
        if (accountPrefsTimers[username]) {
          clearTimeout(accountPrefsTimers[username]);
        }
        accountPrefsTimers[username] = setTimeout(async () => {
          delete accountPrefsTimers[username];
          const acc = findSavedAccount(username);
          if (!acc) return;
          try {
            const res = await fetch('/api/account/prefs', {
              method: 'POST',
              headers: { 'Content-Type': 'application/json' },
              body: JSON.stringify({
                username: acc.username,
                preferred_seats: acc.preferred_seats || [],
                excluded_seats: acc.excluded_seats || [],
              }),
            });
            const data = await res.json();
            if (!data.ok) throw new Error(data.error || '保存失败');
            setAccountPrefsHint(acc.username, '已自动保存');
          } catch (e) {
            setAccountPrefsHint(acc.username, '保存失败');
            showToast('该账号座位偏好保存失败: ' + e.message);
          }
        }, 600);
      }

      function schedulePrefsAutoSave() {
        clearTimeout(prefsSaveTimer);
        prefsSaveTimer = setTimeout(autoSaveAccountPrefs, 500);
      }

      async function autoSaveAccountPrefs() {
        const hint = document.getElementById('prefsSaveHint');
        const preferred = splitSeatCodes(
          document.getElementById('preferInput').value
        );
        const excluded = splitSeatCodes(
          document.getElementById('excludeInput').value
        );
        if (hint) hint.textContent = '保存中...';
        try {
          const res = await fetch('/api/global/prefs', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({
              preferred_seats: preferred,
              excluded_seats: excluded,
            }),
          });
          const data = await res.json();
          if (!data.ok) throw new Error(data.error || '保存失败');
          if (hint) hint.textContent = '全局座位偏好已自动保存';
        } catch (e) {
          if (hint) hint.textContent = '全局座位偏好保存失败';
          showToast('全局座位偏好自动保存失败: ' + e.message);
        }
      }

      function onSeatChipClick(label) {
        const target = getSeatPickTarget();
        if (target.type === 'account') {
          const acc = findSavedAccount(target.username);
          if (!acc) return;
          const field = target.field === 'excluded_seats' ? 'excluded_seats' : 'preferred_seats';
          const list = Array.isArray(acc[field]) ? acc[field].slice() : [];
          const existed = list.includes(label);
          if (existed) {
            acc[field] = list.filter((code) => code !== label);
          } else {
            list.push(label);
            acc[field] = list;
          }
          const name = acc.label || acc.username;
          const fieldName = field === 'excluded_seats' ? '排除' : '优先';
          renderAccountLists();
          setAccountPrefsHint(acc.username, '保存中...');
          scheduleAccountPrefsSave(acc.username);
          showToast(
            existed
              ? `已从 ${name} 的${fieldName}座位移除：${label}`
              : `已加入 ${name} 的${fieldName}座位：${label}`
          );
          return;
        }
        const isExclude = target.field === 'excluded_seats';
        const input = document.getElementById(isExclude ? 'excludeInput' : 'preferInput');
        const list = splitSeatCodes(input.value);
        const existed = list.includes(label);
        const next = existed ? list.filter((code) => code !== label) : list.concat(label);
        input.value = next.join(', ');
        schedulePrefsAutoSave();
        renderSeatChips();
        const fieldName = isExclude ? '全局排除（所有账号永不选）' : '全局优先/备选';
        showToast(
          existed
            ? `已从${fieldName}座位移除：${label}`
            : `已加入${fieldName}座位：${label}`
        );
      }

      function addPreferredSeat(label) {
        const input = document.getElementById('preferInput');
        const list = splitSeatCodes(input.value);
        if (!list.includes(label)) list.push(label);
        input.value = list.join(', ');
        schedulePrefsAutoSave();
        showToast(`已加入全局优先/备选座位：${label}`);
      }

      function removeAccountPrefSeat(idx, field, label) {
        const acc = savedAccounts[idx];
        if (!acc) return;
        acc[field] = (acc[field] || []).filter((code) => code !== label);
        renderAccountLists();
        setAccountPrefsHint(acc.username, '保存中...');
        scheduleAccountPrefsSave(acc.username);
        showToast(`已从 ${acc.label || acc.username} 移除：${label}`);
      }

      function accountPrefTagsHtml(acc, idx, field, tone) {
        const list = acc[field] || [];
        if (!list.length) return '';
        return `<div class="acct-pref-tags">${list
          .map(
            (code) =>
              `<span class="pref-tag pref-tag-${tone}">${escapeHtml(code)}<button type="button" title="移除" onclick="removeAccountPrefSeat(${idx}, '${field}', ${encodedArg(code)})">×</button></span>`
          )
          .join('')}</div>`;
      }

      function renderAccountLists() {
        const checkBox = document.getElementById('accountCheckList');
        const manageBox = document.getElementById('accountsManageList');
        if (!savedAccounts.length) {
          checkBox.innerHTML =
            '<span class="hint" style="margin:0;">暂无已保存账户，请点击右上角「+ 管理账户」添加</span>';
          manageBox.innerHTML =
            '<div class="hint" style="margin:0;">暂无已保存账户，请在下方填写学号和密码添加</div>';
          renderAccountMenu();
          renderSeatPickTargetOptions();
          return;
        }
        checkBox.innerHTML = savedAccounts
          .map((a, idx) => {
            const display =
              a.label && a.label !== a.username
                ? `${a.label} (${a.username})`
                : a.username;
            const prefVal = (a.preferred_seats || []).join(', ');
            const exclVal = (a.excluded_seats || []).join(', ');
            const prefPanel = a.enabled
              ? `
            <div class="acct-pref-panel">
              <div class="acct-pref-row">
                <label>优先</label>
                <input
                  type="text"
                  class="acct-pref-input"
                  data-username="${escapeHtml(a.username)}"
                  data-field="preferred_seats"
                  value="${escapeHtml(prefVal)}"
                  placeholder="如 N2001, N2002（优先于全局）"
                  oninput="onAccountPrefsInput(${idx}, 'preferred_seats', this.value)"
                />
              </div>
              ${accountPrefTagsHtml(a, idx, 'preferred_seats', 'pref')}
              <div class="acct-pref-row">
                <label style="color: var(--red)">排除</label>
                <input
                  type="text"
                  class="acct-pref-input"
                  data-username="${escapeHtml(a.username)}"
                  data-field="excluded_seats"
                  value="${escapeHtml(exclVal)}"
                  placeholder="如 N2003, N2004（永不选）"
                  oninput="onAccountPrefsInput(${idx}, 'excluded_seats', this.value)"
                />
              </div>
              ${accountPrefTagsHtml(a, idx, 'excluded_seats', 'excl')}
              <div class="acct-pref-hint" data-username="${escapeHtml(a.username)}">自动保存到该账户；可输入，也可在上方座位列表选择该账号后点选座位号</div>
            </div>
          `
              : '';
            return `
        <div class="acct-check-item ${a.enabled ? 'checked' : ''}">
          <label class="acct-pill ${a.enabled ? 'checked' : ''}">
            <input type="checkbox" ${a.enabled ? 'checked' : ''} onchange="toggleAccountEnabled(${idx}, this.checked)" />
            <span>${escapeHtml(display)}</span>
          </label>
          ${prefPanel}
        </div>
      `;
          })
          .join('');
        manageBox.innerHTML = savedAccounts
          .map(
            (a, idx) => `
        <div class="acct-manage-row">
          <span><strong>${escapeHtml(a.label || a.username)}</strong> <span style="color:var(--muted);">(${escapeHtml(a.username)})</span></span>
          <span class="row" style="gap: 6px; margin: 0;">
            <button class="btn btn-sm" onclick="editAccount(${idx})">编辑</button>
            <button class="btn btn-sm btn-danger" onclick="removeAccount(${idx})">删除</button>
          </span>
        </div>
      `
          )
          .join('');
        renderAccountMenu();
        renderSeatPickTargetOptions();
      }

      function renderAccountMenu() {
        const menu = document.getElementById('accountMenu');
        if (!menu) return;
        let html = '<div class="acct-menu-title">点击切换当前查看/主账户</div>';
        if (!savedAccounts.length) {
          html +=
            '<div class="hint" style="padding:4px 8px 6px;margin:0;">暂无已保存账户</div>';
        } else {
          html += savedAccounts
            .map((a) => {
              const isAct = activeUsername && a.username === activeUsername;
              const display =
                a.label && a.label !== a.username
                  ? `${a.label} (${a.username})`
                  : a.username;
              return `
            <button type="button" class="acct-menu-item ${isAct ? 'active' : ''}" onclick="switchActiveAccount(${encodedArg(a.username)})">
              <span>${escapeHtml(display)}</span>
              <span>${isAct ? '✓' : ''}</span>
            </button>
          `;
            })
            .join('');
        }
        html += `
        <div class="acct-menu-divider"></div>
        <button type="button" class="acct-menu-item" onclick="closeAccountMenu(); openAccountManager();" style="color:var(--primary);font-weight:600;">
          <span>+ 添加 / 管理账户</span>
        </button>
      `;
        menu.innerHTML = html;
      }

      function toggleAccountMenu(e) {
        if (e) e.stopPropagation();
        renderAccountMenu();
        document.getElementById('accountMenu').classList.toggle('open');
      }

      function closeAccountMenu() {
        const menu = document.getElementById('accountMenu');
        if (menu) menu.classList.remove('open');
      }

      document.addEventListener('click', (e) => {
        const wrap = document.querySelector('.user-switcher');
        if (wrap && !wrap.contains(e.target)) closeAccountMenu();
      });

      async function switchActiveAccount(username) {
        closeAccountMenu();
        // 切换前先把尚未落盘的全局座位偏好保存掉
        if (prefsSaveTimer) {
          clearTimeout(prefsSaveTimer);
          prefsSaveTimer = null;
          await autoSaveAccountPrefs();
        }
        const badge = document.getElementById('userBadge');
        const prevText = badge.textContent;
        badge.textContent = '切换中...';
        try {
          const res = await fetch('/api/account/switch', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ username }),
          });
          const data = await res.json();
          if (!data.ok) throw new Error(data.error || '切换失败');
          activeUsername = data.active_username || username;
          const u = data.user || {};
          badge.textContent = `${u.fullName || u.label || ''} (${u.username || username}) ▾`;
          renderAccountMenu();
          showToast(`已切换当前账户：${u.fullName || u.label || username}`);
          await refreshAll();
        } catch (e) {
          badge.textContent = prevText;
          showToast('切换账户失败: ' + e.message);
        }
      }

      function toggleAccountEnabled(idx, checked) {
        if (!savedAccounts[idx]) return;
        savedAccounts[idx].enabled = !!checked;
        renderAccountLists();
        saveConfig(true);
      }

      function selectAllAccounts(flag) {
        savedAccounts.forEach((a) => {
          a.enabled = !!flag;
        });
        renderAccountLists();
        saveConfig(true);
      }

      function openAccountManager() {
        const details = document.getElementById('accountDetails');
        details.open = true;
        details.scrollIntoView({ behavior: 'smooth', block: 'center' });
        document.getElementById('newAccLabel').focus();
      }

      function resetEditAccountForm() {
        editingAccountIndex = null;
        const labelEl = document.getElementById('newAccLabel');
        const userEl = document.getElementById('newAccUser');
        const passEl = document.getElementById('newAccPass');
        if (labelEl) labelEl.value = '';
        if (userEl) userEl.value = '';
        if (passEl) passEl.value = '';
        const btn = document.getElementById('addAccountBtn');
        const cancelBtn = document.getElementById('cancelEditAccountBtn');
        if (btn) btn.textContent = '+ 添加 / 更新账户';
        if (cancelBtn) cancelBtn.style.display = 'none';
      }

      function cancelEditAccount() {
        resetEditAccountForm();
        showToast('已取消编辑');
      }

      function editAccount(idx) {
        const acc = savedAccounts[idx];
        if (!acc) return;
        editingAccountIndex = idx;
        const details = document.getElementById('accountDetails');
        if (details) details.open = true;
        const labelEl = document.getElementById('newAccLabel');
        const userEl = document.getElementById('newAccUser');
        const passEl = document.getElementById('newAccPass');
        labelEl.value = acc.label || '';
        userEl.value = acc.username || '';
        passEl.value = acc.password || '';
        const btn = document.getElementById('addAccountBtn');
        const cancelBtn = document.getElementById('cancelEditAccountBtn');
        if (btn) btn.textContent = '保存修改';
        if (cancelBtn) cancelBtn.style.display = '';
        if (details) details.scrollIntoView({ behavior: 'smooth', block: 'center' });
        labelEl.focus();
      }

      function collectPendingAccountFromInputs(requireBoth = false) {
        const labelEl = document.getElementById('newAccLabel');
        const userEl = document.getElementById('newAccUser');
        const passEl = document.getElementById('newAccPass');
        const label = labelEl.value.trim();
        const username = userEl.value.trim();
        const password = passEl.value;
        const editing =
          editingAccountIndex !== null ? savedAccounts[editingAccountIndex] : null;
        if (!username && !password) {
          if (requireBoth || editing) {
            showToast('请填写学号和密码');
            return false;
          }
          return true;
        }
        if (!username || !password) {
          showToast('请同时填写学号和密码');
          return false;
        }
        if (editing) {
          const oldUsername = editing.username;
          const duplicate = savedAccounts.find(
            (a, i) => i !== editingAccountIndex && a.username === username
          );
          if (duplicate) {
            showToast('该学号已存在，请直接编辑对应账户');
            return false;
          }
          editing.username = username;
          editing.password = password;
          editing.label = label || username;
          if (activeUsername && activeUsername === oldUsername) {
            activeUsername = username;
          }
          resetEditAccountForm();
          renderAccountLists();
          return true;
        }
        const existing = savedAccounts.find((a) => a.username === username);
        if (existing) {
          existing.password = password;
          existing.label = label || existing.label || username;
          existing.enabled = true;
        } else {
          savedAccounts.push({
            username,
            password,
            label: label || username,
            enabled: true,
            preferred_seats: [],
            excluded_seats: [],
          });
        }
        labelEl.value = '';
        userEl.value = '';
        passEl.value = '';
        renderAccountLists();
        return true;
      }

      async function addOrUpdateAccount() {
        if (!collectPendingAccountFromInputs(true)) return;
        await saveConfig(false);
      }

      async function removeAccount(idx) {
        if (editingAccountIndex !== null) {
          if (editingAccountIndex === idx) {
            resetEditAccountForm();
          } else if (editingAccountIndex > idx) {
            editingAccountIndex -= 1;
          }
        }
        savedAccounts.splice(idx, 1);
        renderAccountLists();
        await saveConfig(false);
      }

      async function loadConfig() {
        const res = await fetch('/api/config');
        const data = await res.json();
        if (!data.ok) return;
        allAreas = data.areas || [];
        resvStatusMap = data.reservation_status_map || {};
        const cfg = data.config || {};
        savedAccounts = normalizeAccounts(cfg.accounts);
        activeUsername =
          data.active_username ||
          cfg.username ||
          (savedAccounts[0] ? savedAccounts[0].username : '');
        renderAccountLists();
        applyGlobalPrefsToInputs(cfg);
        const prefsHint = document.getElementById('prefsSaveHint');
        if (prefsHint) {
          prefsHint.textContent = '全局座位偏好自动保存；各账号自己的优先座位始终优先于这里';
        }
        selectedAliases = (
          cfg.default_areas || ['2f-open', '2f-booth']
        ).slice();
        switchCampus(cfg.campus || 'nanhu');
      }

      async function saveConfig(silent = false) {
        if (!silent) {
          if (!collectPendingAccountFromInputs(false)) return;
        }
        const preferred = splitSeatCodes(
          document.getElementById('preferInput').value
        );
        const excluded = splitSeatCodes(
          document.getElementById('excludeInput').value
        );
        const payload = {
          active_username: activeUsername,
          accounts: savedAccounts,
          campus: currentCampus,
          default_areas: selectedAliases.length
            ? selectedAliases
            : ['2f-open', '2f-booth'],
          global_preferred_seats: preferred,
          global_excluded_seats: excluded,
        };
        try {
          const res = await fetch('/api/config', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify(payload),
          });
          const data = await res.json();
          if (data.ok) {
            if (data.config && Array.isArray(data.config.accounts)) {
              savedAccounts = normalizeAccounts(data.config.accounts);
              renderAccountLists();
            }
            if (!silent) {
              showToast(`配置已保存（共 ${savedAccounts.length} 个账户）`);
              refreshAll();
            }
          } else {
            showToast('保存失败: ' + (data.error || '未知错误'));
          }
        } catch (e) {
          showToast('保存请求失败: ' + e.message);
        }
      }


/* ==================== 预约记录、任务控制与实时日志 ==================== */

      async function loadAreas() {
        const date =
          document.getElementById('dateInput').value || tomorrowStr();
        const start = document.getElementById('startSelect').value || '08:00';
        const end = document.getElementById('endSelect').value || '22:00';
        updateDurationHint();
        try {
          const res = await fetch(
            `/api/areas?date=${encodeURIComponent(date)}&start=${encodeURIComponent(start)}&end=${encodeURIComponent(end)}`
          );
          const data = await res.json();
          if (!data.ok) throw new Error(data.error);
          allAreas = data.areas || [];
          if (data.user && data.user.username) {
            activeUsername = data.user.username;
            document.getElementById('userBadge').textContent =
              `${data.user.fullName || ''} (${data.user.username}) ▾`;
            renderAccountMenu();
          }
          if (data.bookable_dates && data.bookable_dates.length) {
            document.getElementById('openDatesHint').textContent =
              `开放日期：${data.bookable_dates.join(' / ')}`;
          }
          renderAreas();
        } catch (e) {
          document.getElementById('userBadge').textContent =
            '未连接（点击切换） ▾';
          renderAccountMenu();
          showToast('刷新空位失败: ' + e.message);
        }
      }

      // 状态映射由后端 /api/config 下发（与 Python 端 RESERVATION_STATUS_MAP 同源）
      let resvStatusMap = {};

      function formatResvStatus(status) {
        const raw = String(status || '').trim();
        if (!raw) return '未知';
        return resvStatusMap[raw.toUpperCase()] || '未知状态';
      }

      // 与后端 ccnu/core.py 中的状态集合保持一致
      const IN_USE_STATUSES = new Set(['CHECK_IN', 'LEAVE_EARLY', 'AWAY']);
      const ACTIVE_STATUSES = new Set(['RESERVE', ...IN_USE_STATUSES]);
      const IN_USE_TONE_STATUSES = new Set([
        'CHECK_IN', 'CHECKIN', 'SIGN_IN', 'SIGNIN', 'IN_USE', 'USING', 'USE',
      ]);
      const AWAY_STATUSES = new Set(['LEAVE', 'TEMP_LEAVE', 'AWAY', 'LEAVE_EARLY']);
      const VIOLATION_STATUSES = new Set(['NO_SIGN', 'VIOLATION', 'DEFAULT', 'BREACH']);
      const TERMINAL_STATUSES = new Set([
        'STOP', 'STOPPED', 'FINISH', 'FINISHED', 'END', 'ENDED',
        'COMPLETE', 'COMPLETED', 'CHECK_OUT', 'CHECKOUT', 'OVER',
        'CANCEL', 'CANCELED', 'CANCELLED', 'TIMEOUT', 'EXPIRED', 'OVERDUE',
      ]);

      function resvStatusTone(status) {
        const s = String(status || '').trim().toUpperCase();
        if (s === 'RESERVE' || s === 'MAKE') return 'reserve';
        if (AWAY_STATUSES.has(s)) return 'away';
        if (IN_USE_TONE_STATUSES.has(s)) return 'inuse';
        if (VIOLATION_STATUSES.has(s)) return 'violation';
        if (TERMINAL_STATUSES.has(s)) return 'done';
        return 'unknown';
      }

      function isResvInUse(item) {
        if (!item) return false;
        const status = String(item.status || '').trim().toUpperCase();
        if (IN_USE_STATUSES.has(status)) return true;
        if (TERMINAL_STATUSES.has(status) || status === 'RESERVE') return false;
        return !!item.isSign;
      }

      function renderResvCard(item, isCurrent = false) {
        const status = String(item.status || '').trim().toUpperCase();
        const tone = resvStatusTone(item.status);
        const statusLabel = formatResvStatus(item.status);
        const canAct = isCurrent || ACTIVE_STATUSES.has(status);
        const actionLabel = isResvInUse(item) ? '结束使用' : '取消预约';
        const room = escapeHtml(item.roomName || item.location || '');
        const seat = escapeHtml(item.seatLabel || '未知座位');
        const date = escapeHtml(item.makeDateStr || '');
        const begin = escapeHtml(item.makeBeginStr || '');
        const end = escapeHtml(item.makeEndStr || '');
        const timeText = begin || end ? `${begin}-${end}` : '';
        return `
          <div class="resv-card resv-card-${tone}${isCurrent ? ' resv-card-current' : ''}">
            <div class="resv-card-top">
              <div class="resv-status resv-status-${tone}">
                <span class="resv-status-dot"></span>
                <span>${escapeHtml(statusLabel)}</span>
                ${isCurrent ? '<span class="resv-now-tag">当前生效</span>' : ''}
              </div>
              ${canAct ? `<button class="resv-action" onclick="endReservation(${encodedArg(item.id)})">${actionLabel}</button>` : ''}
            </div>
            <div class="resv-seat-line">
              <span class="resv-seat-label">${seat}</span>
              ${room ? `<span class="resv-room">${room}</span>` : ''}
            </div>
            <div class="resv-sub">${[date, timeText].filter(Boolean).join(' ') || '时间待定'}</div>
          </div>
        `;
      }

      async function loadStatus() {
        const box = document.getElementById('statusContainer');
        try {
          const res = await fetch('/api/status');
          const data = await res.json();
          if (!data.ok) throw new Error(data.error);
          const history = (data.history || []).filter(
            (item) => !(data.current && item.id === data.current.id)
          ).slice(0, 4);
          let html = '';
          if (data.current) {
            html += renderResvCard(data.current, true);
          } else {
            html += '<div class="resv-empty">当前暂无生效中的预约</div>';
          }
          html += history.map((item) => renderResvCard(item, false)).join('');
          if (!data.current && !history.length) {
            html = '<div class="resv-empty">暂无预约记录</div>';
          }
          box.innerHTML = html;
        } catch (e) {
          box.innerHTML = `<div class="hint" style="color:var(--red);">获取预约记录失败: ${escapeHtml(e.message)}</div>`;
        }
      }

      async function endReservation(id) {
        if (
          !confirm(
            '确定要结束/取消这条预约吗？使用中的座位会立即结束使用，未开始的预约会被取消。'
          )
        )
          return;
        try {
          const res = await fetch('/api/reservation/end', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ id }),
          });
          const data = await res.json();
          if (data.ok) {
            showToast(data.message || '操作成功');
            loadStatus();
            loadAreas();
          } else {
            showToast('操作失败: ' + data.error);
          }
        } catch (e) {
          showToast('请求失败: ' + e.message);
        }
      }

      async function startTask(mode) {
        mode = mode || 'snipe';
        const isSnipe = mode === 'snipe';
        const isWatch = mode === 'watch';
        const sameSeatEl = document.getElementById('watchSameSeat');
        const sameSeat = isWatch && !!(sameSeatEl && sameSeatEl.checked);
        if (!selectedAliases.length && !sameSeat) {
          showToast('请至少选择一个图书馆区域');
          return;
        }
        const enabledAccounts = savedAccounts.filter((a) => a.enabled);
        const pickedAccounts = enabledAccounts.map((a) => a.username);
        if (!pickedAccounts.length) {
          showToast('请至少勾选 1 个参战账户');
          return;
        }
        const durId = isSnipe
          ? 'totalDurationInput'
          : isWatch
            ? 'watchDurationInput'
            : 'bookDuration';
        const rawDur = document.getElementById(durId).value.trim();
        const parsedDur =
          rawDur === '' ? (isSnipe ? 120 : 0) : parseFloat(rawDur);
        const endpoint = isSnipe
          ? '/api/task/snipe'
          : isWatch
            ? '/api/task/watch'
            : '/api/task/book';

        const payload = {
          accounts: enabledAccounts.map((a) => ({
            username: a.username,
            preferred_seats: (a.preferred_seats || []).slice(),
            excluded_seats: (a.excluded_seats || []).slice(),
          })),
          date: document.getElementById('dateInput').value,
          start: document.getElementById('startSelect').value,
          end: document.getElementById('endSelect').value,
          areas: selectedAliases,
          prefer: splitSeatCodes(document.getElementById('preferInput').value),
          exclude: splitSeatCodes(
            document.getElementById('excludeInput').value
          ),
          at:
            document.getElementById('snipeTimeInput').value.trim() ||
            '18:00:00',
          total_duration: Number.isNaN(parsedDur)
            ? isSnipe
              ? 120
              : 0
            : parsedDur,
          dry_run: document.getElementById('dryRunCheck').checked,
        };
        if (!isWatch) {
          const consecEl = document.getElementById(
            isSnipe ? 'snipeConsecutive' : 'bookConsecutive'
          );
          payload.consecutive = !!(consecEl && consecEl.checked);
          if (payload.consecutive && pickedAccounts.length !== 2) {
            showToast('勾选「约连号」需要恰好勾选 2 个账号');
            return;
          }
        }

        const readNumber = (id, fallback) =>
          parseFloat(document.getElementById(id).value) || fallback;
        if (isWatch) {
          payload.watch_targets = splitSeatCodes(
            document.getElementById('watchTargetInput').value
          );
          payload.same_seat = sameSeat;
        }
        if (isSnipe) {
          payload.seat_timeout = readNumber('seatTimeoutInput', 2);
        }
        payload.interval = readNumber(
          isWatch
            ? 'watchIntervalInput'
            : isSnipe
              ? 'intervalInput'
              : 'bookIntervalInput',
          isWatch ? 3 : 0.05
        );
        payload.req_timeout = readNumber('reqTimeoutInput', 2);

        const res = await fetch(endpoint, {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify(payload),
        });
        const data = await res.json();
        if (!data.ok) {
          showToast('启动失败: ' + data.error);
          return;
        }
        renderTaskState(data.state);
        const label = isWatch ? '蹲点换座' : isSnipe ? '定时抢座' : '立即预约';
        showToast(`${label}任务已启动`);
      }

      async function stopTask(mode) {
        const res = await fetch('/api/task/stop', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify(mode ? { mode } : {}),
        });
        const data = await res.json();
        if (data.ok) {
          renderTaskState(data.state);
          const label = { snipe: '定时抢座', book: '立即预约', watch: '蹲点换座' }[mode];
          showToast(label ? `已停止${label}` : '已停止当前任务');
        }
      }

      const MODE_SHORT_LABELS = { snipe: '定时', book: '立即', watch: '蹲点' };
      const MODE_FULL_LABELS = { snipe: '定时抢座', book: '立即预约', watch: '蹲点换座' };
      const lastTaskStatuses = {};
      let currentLogs = [];

      function renderLogs() {
        const logBox = document.getElementById('logBox');
        if (!logBox) return;
        const filterEl = document.getElementById('logModeFilter');
        const filter = filterEl ? filterEl.value : 'all';
        const logs = (currentLogs || []).filter(
          (item) => filter === 'all' || (item.mode || '') === filter
        );
        if (!logs.length) {
          logBox.innerHTML =
            '<div class="log-line"><span class="log-time">--:--:--</span>暂无日志记录</div>';
          return;
        }
        const atBottom =
          logBox.scrollTop + logBox.clientHeight >= logBox.scrollHeight - 28;
        logBox.innerHTML = logs
          .map((item) => {
            const mode = item.mode || '';
            const modeBadge = mode
              ? `<span class="log-mode log-mode-${escapeHtml(mode)}">[${escapeHtml(MODE_SHORT_LABELS[mode] || mode)}]</span>`
              : '';
            return (
              `<div class="log-line log-${escapeHtml(item.level || 'info')}">` +
              `<span class="log-time">[${escapeHtml(item.time || '')}]</span>${modeBadge}${escapeHtml(item.msg || '')}</div>`
            );
          })
          .join('');
        if (atBottom) logBox.scrollTop = logBox.scrollHeight;
      }

      function renderTaskState(st) {
        const tasks = st.tasks || {};
        ['snipe', 'book', 'watch'].forEach((mode) => {
          const task = tasks[mode] || { status: 'idle' };
          const prev = lastTaskStatuses[mode] || 'idle';
          if (prev !== 'success' && task.status === 'success') {
            playSuccessChime();
            const okLabel =
              mode === 'watch' ? '蹲点换座成功' : `${MODE_FULL_LABELS[mode] || ''}成功`;
            showToast(`${okLabel}！请查看右侧预约记录`);
            loadStatus();
          }
          lastTaskStatuses[mode] = task.status || 'idle';
        });
        lastStatus = st.status;

        const activeTasks = Object.values(tasks).filter(
          (t) => t.status === 'waiting' || t.status === 'running'
        );
        const runningTasks = activeTasks.filter((t) => t.status === 'running');
        const tag = document.getElementById('taskStatusTag');
        const map = {
          idle: ['空闲', 'status-idle'],
          waiting: ['定时等待中', 'status-waiting'],
          running: ['高频抢座中', 'status-running'],
          success: ['预约成功', 'status-success'],
          failed: ['未成功', 'status-failed'],
          stopped: ['已停止', 'status-stopped'],
        };
        let label;
        let cls;
        if (activeTasks.length > 1) {
          const waitingCount = activeTasks.length - runningTasks.length;
          label = `多任务运行中（${runningTasks.length} 运行${waitingCount ? ` / ${waitingCount} 等待` : ''}）`;
          cls = runningTasks.length ? 'status-running' : 'status-waiting';
        } else if (activeTasks.length === 1) {
          const only = activeTasks[0];
          label =
            only.status === 'waiting'
              ? '定时等待中'
              : only.mode === 'watch'
                ? '蹲点监控中'
                : only.mode === 'snipe'
                  ? '高频抢座中'
                  : '立即预约中';
          cls = only.status === 'waiting' ? 'status-waiting' : 'status-running';
        } else {
          [label, cls] = map[st.status] || ['空闲', 'status-idle'];
        }
        tag.textContent = label;
        tag.className = `status-tag ${cls}`;

        // 每个模式独立启停：定时抢座与蹲点换座可以同时运行
        [
          ['snipe', 'btnSnipe', 'btnStopSnipe'],
          ['book', 'btnBook', 'btnStopBook'],
          ['watch', 'btnWatch', 'btnStopWatch'],
        ].forEach(([mode, startId, stopId]) => {
          const task = tasks[mode] || {};
          const busy = task.status === 'waiting' || task.status === 'running';
          const startEl = document.getElementById(startId);
          const stopEl = document.getElementById(stopId);
          if (startEl) startEl.disabled = busy;
          if (stopEl) stopEl.disabled = !busy;
        });

        currentTargetTs = activeTasks.length ? st.target_ts : null;
        document.getElementById('countdownSummary').textContent = st.summary || '';
        updateCountdown();

        // 实时遥测面板：优先当前标签页的运行任务，否则显示任一运行中的任务
        let picked = null;
        if (tasks[currentMode] && tasks[currentMode].status === 'running') {
          picked = tasks[currentMode];
        } else if (runningTasks.length) {
          picked = runningTasks[0];
        } else if (tasks[currentMode] && tasks[currentMode].status !== 'idle') {
          picked = tasks[currentMode];
        } else if (activeTasks.length) {
          picked = activeTasks[0];
        }
        const tele = (picked && picked.telemetry) || st.telemetry || {};
        const teleBox = document.getElementById('telemetryBox');
        if (
          picked &&
          (picked.status === 'running' ||
            tele.attempt_count > 0 ||
            tele.scan_count > 0)
        ) {
          teleBox.classList.add('show');
          const prefix = picked.mode
            ? `[${MODE_SHORT_LABELS[picked.mode] || picked.mode}] `
            : '';
          const targetText = tele.current_seat
            ? `${prefix}当前锁定：${(tele.current_area || '').replace('南湖分馆', '')} · ${tele.current_seat}`
            : `${prefix}正在扫描空位（第 ${tele.scan_count || 0} 轮）...`;
          document.getElementById('teleTarget').textContent = targetText;
          if (picked.mode === 'book') {
            document.getElementById('teleSeatTimer').textContent = '轮询所选区域';
            document.getElementById('teleProgress').style.width = '0%';
          } else {
            document.getElementById('teleSeatTimer').textContent =
              `${Number(tele.seat_elapsed || 0).toFixed(1)}s / ${Number(tele.seat_timeout || 2).toFixed(1)}s`;
            const pct = tele.seat_timeout
              ? Math.min(100, (tele.seat_elapsed / tele.seat_timeout) * 100)
              : 0;
            document.getElementById('teleProgress').style.width = `${pct}%`;
          }
          document.getElementById('teleTotalTime').textContent =
            tele.total_duration && tele.total_duration > 0
              ? `${Math.round(tele.total_elapsed || 0)}s / ${Math.round(tele.total_duration)}s`
              : `${Math.round(tele.total_elapsed || 0)}s / 持续扫描`;
          document.getElementById('teleAttempts').textContent =
            `${tele.scan_count || 0} / ${tele.attempt_count || 0}`;
          document.getElementById('teleSwitches').textContent =
            tele.switched_count || 0;
        } else {
          teleBox.classList.remove('show');
        }

        currentLogs = st.logs || [];
        renderLogs();
      }

      function updateCountdown() {
        const now = new Date();
        document.getElementById('liveClock').textContent =
          `${String(now.getHours()).padStart(2, '0')}:${String(now.getMinutes()).padStart(2, '0')}:${String(now.getSeconds()).padStart(2, '0')}`;

        const box = document.getElementById('countdownBox');
        if (!currentTargetTs) {
          box.classList.remove('show');
          return;
        }
        const diff = Math.max(
          0,
          Math.floor(currentTargetTs - Date.now() / 1000)
        );
        const h = String(Math.floor(diff / 3600)).padStart(2, '0');
        const m = String(Math.floor((diff % 3600) / 60)).padStart(2, '0');
        const s = String(diff % 60).padStart(2, '0');
        document.getElementById('countdownTime').textContent = `${h}:${m}:${s}`;
        box.classList.add('show');
      }

      async function pollTaskState() {
        try {
          const res = await fetch('/api/task/state');
          const data = await res.json();
          if (data.ok) renderTaskState(data.state);
        } catch (_) {}
      }

      async function shutdownServer() {
        if (!confirm('确定要关闭本地预约助手服务吗？')) return;
        try {
          await fetch('/api/shutdown', { method: 'POST', body: '{}' });
        } catch (_) {}
        document.body.innerHTML =
          '<div style="text-align:center;margin-top:120px;font-family:sans-serif;"><h2>服务已关闭</h2><p style="color:#64748b;">可关闭此页面，下次双击启动图标即可重新打开。</p></div>';
      }

      async function refreshAll() {
        await Promise.all([loadAreas(), loadStatus(), pollTaskState()]);
      }


/* ==================== 初始化与轮询 ==================== */

      let refresh18Timers = [];
      function scheduleRefreshAt1800() {
        refresh18Timers.forEach((t) => clearTimeout(t));
        refresh18Timers = [];
        const now = new Date();
        const next = new Date(now);
        next.setHours(18, 0, 0, 0);
        if (next.getTime() <= now.getTime()) next.setDate(next.getDate() + 1);
        const waitMs = Math.max(0, next.getTime() - now.getTime());
        const fire = () => {
          // 18:00 放票后立即刷新，并短重试覆盖服务端放票延迟
          [150, 800, 2000].forEach((delay) => {
            refresh18Timers.push(setTimeout(() => loadAreas(), delay));
          });
          // 安排次日 18:00 再次刷新
          refresh18Timers.push(setTimeout(scheduleRefreshAt1800, 5000));
        };
        refresh18Timers.push(setTimeout(fire, waitMs));
      }

      async function init() {
        ['preferInput', 'excludeInput'].forEach((id) => {
          document.getElementById(id).addEventListener('input', schedulePrefsAutoSave);
        });
        const areasBox = document.getElementById('areasContainer');
        if (areasBox) {
          areasBox.addEventListener(
            'scroll',
            () => {
              if (!floorList.length) return;
              const groups = areasBox.querySelectorAll('.floor-group');
              if (!groups.length) return;
              const boxTop = areasBox.getBoundingClientRect().top;
              let cur = 0;
              const maxScroll = areasBox.scrollHeight - areasBox.clientHeight;
              if (maxScroll > 0 && areasBox.scrollTop >= maxScroll - 2) {
                cur = groups.length - 1;
              } else {
                groups.forEach((g, i) => {
                  if (g.getBoundingClientRect().top - boxTop <= 16) cur = i;
                });
              }
              if (cur !== activeFloorIndex) {
                activeFloorIndex = cur;
                updateFloorNavActive();
              }
            },
            { passive: true }
          );
        }
        await loadConfig();
        setDateMode('tomorrow');
        scheduleRefreshAt1800();
        await loadStatus();
        await pollTaskState();
        setInterval(pollTaskState, 800);
        setInterval(updateCountdown, 500);
      }

      init();


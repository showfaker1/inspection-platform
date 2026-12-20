/* 六面采集沿用看板的工位会话、相机列表和帧版本。仅人工点击保存才建立零件素材。 */
(() => {
    'use strict';
    const byId = id => document.getElementById(id);
    const validId = /^[A-Za-z0-9][A-Za-z0-9_.-]{0,47}$/;
    const previous = new Map(); // 每台相机最近成功保存的接收时间，切换零件时也不能重复抓同一帧。

    function install() {
        const heading = byId('sixId')?.parentElement;
        if (!heading || byId('cap-open')) return;
        heading.classList.add('capture-heading');
        byId('sixId').insertAdjacentHTML('beforebegin',
            '<button id="cap-open" type="button" class="cap-action" aria-haspopup="dialog">采集</button>');
        byId('cap-open').onclick = () => window.openCapturePanel();
        for (const key of FACE_KEYS) {
            const photo = byId('img-' + key);
            const add = document.createElement('button');
            add.type = 'button';
            add.className = 'cap-empty';
            add.textContent = '＋';
            add.title = '采集' + FACE_NAMES[key];
            add.setAttribute('aria-label', add.title);
            add.onclick = () => window.openCapturePanel(key);
            add.ondblclick = e => e.stopPropagation();
            photo.after(add);
        }
        const reportHeading = byId('reportBox').closest('.panel').querySelector('.panel-head');
        reportHeading.insertAdjacentHTML('beforeend',
            '<a id="cap-edit" class="cap-action" hidden>人工判定</a>');
        const edit = byId('cap-edit');
        edit.ondblclick = e => e.stopPropagation();
        function syncEdit() {
            edit.hidden = !CUR_PART;
            if (CUR_PART) edit.href = '/part/' + encodeURIComponent(CUR_PART.pid) + '/edit';
            else edit.removeAttribute('href');
        }
        new MutationObserver(syncEdit).observe(byId('sixId'), {childList:true, characterData:true, subtree:true});
        syncEdit();
        document.body.insertAdjacentHTML('beforeend', `
          <dialog id="cap-panel" aria-labelledby="cap-title">
            <header><h2 id="cap-title" tabindex="-1">逐面拍摄</h2><span id="cap-progress"></span><button id="cap-close" type="button" aria-label="关闭采集">×</button></header>
            <div class="cap-fields">
              <label>零件编号<div class="cap-id"><input id="cap-pid" maxlength="48" autocomplete="off" spellcheck="false"><button type="button" id="cap-new">新编号</button></div></label>
              <label>实体相机<select id="cap-camera"></select></label>
            </div>
            <div class="cap-screen"><img id="cap-preview" alt="相机实时预览" hidden><span id="cap-state"></span></div>
            <div id="cap-sides" role="group" aria-label="选择视角"></div>
            <p class="cap-help">把选中的一面朝向相机。等画面稳定后按 <kbd>空格</kbd> 或点拍摄，提示已保存后再翻面。</p>
            <p id="cap-message" role="status" aria-live="polite"></p>
            <footer><a id="cap-judge" hidden>人工判定合格或不合格 →</a><button id="cap-save" type="button">保存正面</button></footer>
          </dialog>`);
        const dialog = byId('cap-panel'), pid = byId('cap-pid'), camera = byId('cap-camera');
        const preview = byId('cap-preview'), save = byId('cap-save'), judge = byId('cap-judge');
        const message = byId('cap-message');
        let station, side, record, timer, frame, busy = false, complete = false;
        const buttons = FACE_KEYS.map(key => {
            const button = document.createElement('button');
            button.type = 'button';
            button.onclick = () => { choose(key); note('请将' + FACE_NAMES[key] + '朝向相机。'); };
            byId('cap-sides').append(button);
            return button;
        });
        function note(text, failed = false) {
            message.textContent = text;
            message.classList.toggle('failed', failed);
        }
        function choose(key) {
            side = key;
            complete = false;
            const count=FACE_KEYS.filter(k=>record?.['pic_'+k]).length;
            byId('cap-progress').textContent = '已保存 ' + count + ' / 6 面';
            buttons.forEach((button, i) => {
                const k = FACE_KEYS[i];
                const path=mediaURL(record?.['pic_' + k]);
                if (button.dataset.preview !== path) {
                    button.dataset.preview=path;
                    button.replaceChildren();
                    if (path) {
                        const img=document.createElement('img');
                        img.src=path; img.alt='';
                        button.append(img);
                    }
                    button.append(document.createTextNode(FACE_NAMES[k] + (path ? ' ✓' : '')));
                }
                button.setAttribute('aria-pressed', String(k === side));
            });
            judge.hidden = !record;
            if (record) judge.href = '/part/' + encodeURIComponent(record.pid) + '/edit';
            else judge.removeAttribute('href');
            save.textContent = (record?.['pic_'+side] ? '重拍' : '拍摄') + FACE_NAMES[side] + '并上传';
            refresh();
        }
        function newNumber() {
            const suffix = crypto.getRandomValues(new Uint16Array(1))[0].toString(16).padStart(4,'0');
            return 'P-' + Date.now() + '-' + suffix;
        }
        function setPart(id, key) {
            if (id !== undefined) pid.value = id;
            record = CUR_LIST.find(p => String(p.pid) === pid.value.trim());
            choose(key || FACE_KEYS.find(k => !record?.['pic_' + k]) || 'front');
            if (!validId.test(pid.value.trim())) {
                note('编号以字母或数字开头，可包含点、短横线或下划线，最长 48 位。', true);
            } else {
                note(record ? '已打勾的面可选中重拍。请确认当前预览与所选视角一致。' : '拍下第一面后自动建档，六面使用同一编号。');
            }
        }
        pid.oninput = () => setPart(undefined, side);
        byId('cap-new').onclick = () => { setPart(newNumber()); pid.select(); };
        // 多路总览是合成图。明确要求选择实体相机，避免把其他采集电脑的图片存入本件。
        function refresh() {
            if (!station) station = bridge.station;
            const physical = bridge.sources.filter(c => !c.virtual && validId.test(c.camera_id));
            const ids = JSON.stringify(physical.map(c => c.camera_id));
            if (camera.dataset.ids !== ids) {
                const old = camera.value;
                camera.replaceChildren(new Option('请选择实体相机',''), ...physical.map(c => new Option(c.camera_id, c.camera_id)));
                camera.value = physical.some(c => c.camera_id === old) ? old : '';
                camera.dataset.ids = ids;
            }
            const c = physical.find(row => row.camera_id === camera.value);
            const online = bridge.online && station === bridge.station && c?.online;
            const src = online ? mediaURL(c.url) : '';
            if (!src || frame?.id !== camera.value) {
                frame = null;
                preview.hidden = true;
            }
            if (src && preview.getAttribute('src') !== src) {
                preview.onload = () => {
                    if (dialog.open && camera.value === c.camera_id && preview.getAttribute('src') === src) {
                        frame = {id:c.camera_id, received:c.received, full:c.full_capture===true};
                        preview.hidden = false;
                        refresh();
                    }
                };
                preview.onerror = () => { frame = null; preview.hidden = true; };
                preview.src = src;
            }
            if (!src) preview.removeAttribute('src');
            const fresh = frame && frame.received > (previous.get(frame.id) || 0);
            byId('cap-state').textContent = !c ? '请选择在线的实体相机' : !online ? '相机离线或同步中断' :
                !frame ? '正在读取画面…' : !fresh ? '等待下一帧…' :
                (frame.full ? '原尺寸拍摄' : '保存预览图') + ' · ' + ageText(c.age_s);
            save.disabled = busy || complete || !fresh || !validId.test(pid.value.trim());
        }
        camera.onchange = refresh;
        // 仅弹窗内启用单次快捷键。输入编号、操作下拉框或长按时禁止连续触发。
        dialog.addEventListener('keydown', event => {
            if (event.code !== 'Space' || event.altKey || event.ctrlKey || event.metaKey ||
                event.target.closest('input,select,a') || event.isComposing) return;
            event.preventDefault();
            if (!event.repeat && !busy && !save.disabled) save.click();
        });
        function lock(value) {
            busy = value;
            for (const el of dialog.querySelectorAll('button,select,input')) el.disabled = value;
            judge.toggleAttribute('hidden', value || !record);
            refresh();
        }
        async function request(url, options = {}) {
            const controller = new AbortController();
            const timeout = setTimeout(() => controller.abort(), 15000);
            try {
                const response = await fetch(url, {cache:'no-store', credentials:'same-origin', signal:controller.signal, ...options});
                if (response.status === 401) throw new Error('登录已过期，请重新登录。');
                const result = await response.json();
                if (!response.ok || result.ok === false) throw new Error(result.error || '保存未确认，请刷新后核对。');
                return result;
            } catch (error) {
                if (error.name === 'AbortError' || error instanceof TypeError || error instanceof SyntaxError)
                    throw new Error('网络中断或响应超时，请先核对已存照片再重试。');
                throw error;
            } finally { clearTimeout(timeout); }
        }
        save.onclick = async () => {
            if (busy || save.disabled) return;
            const id = pid.value.trim(), cam = camera.value, key = side, full = frame.full;
            lock(true);
            note('正在核对零件和视角…');
            try {
                // 兼容手工输入的不在最近一页内的旧编号。提交时再由后端比较该视角的版本。
                const data = await request('/api/data?' + new URLSearchParams({pid:id, station}));
                if (data.station !== station) throw new Error('工位已经切换，请重新打开采集。');
                const part = data.part_list.find(p => String(p.pid) === id);
                const asset = part?.['pic_' + key] || '';
                if (part && !record && !asset &&
                    !confirm('编号 ' + id + ' 已存在，确认向这个零件补充' + FACE_NAMES[key] + '照片？')) {
                    note('已取消保存。'); return;
                }
                if (asset && !confirm('零件 ' + id + ' 的' + FACE_NAMES[key] + '已有照片，确认替换？')) {
                    note('已保留原照片。'); return;
                }
                const form = new FormData();
                for (const [k,v] of Object.entries({station, pid:id, camera_id:cam, side:key, expected_asset:asset})) form.set(k,v);
                if (previous.has(cam)) form.set('previous_received', String(previous.get(cam)));
                if (full) form.set('full_resolution','true');
                note('请保持不动，正在' + (full ? '拍摄并上传' : '存入预览图 · ') + FACE_NAMES[key] + '…');
                const saved = await request('/camera/snapshot', {method:'POST', body:form});
                if (!saved.ok || saved.pid !== id || saved.side !== key) throw new Error('保存未确认，请核对零件记录。');
                previous.set(cam, saved.received || frame?.received || 0);
                record = {...part, pid:id, ['pic_' + key]:saved.asset_url || true};
                const cursor = FACE_KEYS.indexOf(key) + 1;
                const next = [...FACE_KEYS.slice(cursor), ...FACE_KEYS.slice(0,cursor)].find(k => !record['pic_' + k]);
                choose(next || key);
                if (!next) {
                    complete = true;
                    save.textContent = '六面已齐';
                }
                const size = saved.width && saved.height ? '（' + saved.width + ' × ' + saved.height + '）' : '';
                note('已保存' + FACE_NAMES[key] + size + (next ? '。请翻至' + FACE_NAMES[next] + '。' : '。六面已齐，仍为待判定。'));
                byId('partSearch').value = '';
                pickPart(id);
            } catch (error) { note(error.message, true); }
            finally { lock(false); byId('cap-title').focus({preventScroll:true}); }
        };
        dialog.oncancel = event => { if (busy) event.preventDefault(); };
        byId('cap-close').onclick = () => dialog.close();
        dialog.onclose = () => {
            clearInterval(timer);
            preview.removeAttribute('src');
            frame = null;
        };
        window.openCapturePanel = (key, id) => {
            if (dialog.open) return;
            if (overlayOpen) closeSheet();
            station = bridge.station;
            dialog.showModal();
            refresh();
            camera.value = selectedCamera()?.virtual ? '' : bridge.camera;
            setPart(id || CUR_PART?.pid || newNumber(), FACE_KEYS.includes(key) ? key : null);
            byId('cap-title').focus({preventScroll:true});
            timer = setInterval(refresh, 320);
        };
    }
    if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', install);
    else install();
})();

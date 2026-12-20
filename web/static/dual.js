/* 双工位页面只发出业务请求。设备凭据只留在采集端，设备动作和判定以服务器回执为准。 */
(() => {
  'use strict';
  const $ = id => document.getElementById(id);
  const esc = v => String(v ?? '').replace(/[&<>"']/g, c =>
    ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
  const date = ts => ts ? new Date(ts * 1000).toLocaleString('sv-SE') : '—';
  const clock = ts => date(ts).slice(-8);
  const tone = v => v === 'OK' ? 'good' : v === 'NG' ? 'bad' : 'wait';
  const result = v => v ? `<b class="${tone(v)}">${esc(v)}</b>` : '<span class="muted">—</span>';
  const names = {A:'外观缺陷', B:'尺寸检测'};
  const labels = {
    A_QUEUED:'外观待拍', A_CLAIMED:'外观拍摄中', A_REVIEW:'外观待复核',
    A_EXPIRED:'外观超时', A_FAILED:'外观采集失败', A_NG:'外观不合格',
    WAIT_HANDOFF:'待移交', WAIT_B:'已移交 · 待拍',
    B_QUEUED:'尺寸待拍', B_CLAIMED:'尺寸拍摄中', B_REVIEW:'尺寸待复核',
    B_EXPIRED:'尺寸超时', B_FAILED:'尺寸采集失败', B_NG:'尺寸不合格', OK:'两站合格'
  };
  const progress = {queued:'排队中', claimed:'拍摄中', captured:'已拍 · 待复核', expired:'已超时', failed:'采集失败'};
  const disposal = {confirmed:'已人工剔除', failed:'处置失败', pending:'待处置'};
  const abnormal = p => /_(FAILED|EXPIRED)$/.test(p.phase) || p.disposition === 'failed';
  const phase = p => `<span class="${abnormal(p) ? 'bad' : tone(p.verdict)}">${esc(labels[p.phase] || p.phase)}${p.disposition ? ' · '+disposal[p.disposition] : ''}</span>`;
  let state, selected='', query='', admin=false, online=false, busy=false, version=0, noticeTimer;
  const feed = stage => state?.cameras.find(c => c.stage === stage);
  const canShoot = stage => online && admin && feed(stage)?.online;
  const code = value => /^[A-Za-z0-9][A-Za-z0-9_.-]{0,47}$/.test(value);
  const uuid = () => Array.from(crypto.getRandomValues(new Uint8Array(12)), n => n.toString(16).padStart(2,'0')).join('');
  function notify(text) {
    if ($('popup').open) {
      $('err').textContent = text;
      return;
    }
    $('toast').textContent = text;
    $('toast').hidden = false;
    clearTimeout(noticeTimer);
    noticeTimer = setTimeout(() => { $('toast').hidden = true; }, 3800);
  }
  function modal(title, content, large=false) {
    $('title').textContent = title;
    $('body').innerHTML = content + '<p class="err tip" id="err" role="alert"></p>';
    $('popup').classList.toggle('large',large);
    $('popup').showModal();
    $('popup').scrollTop = 0;
  }
  $('dismiss').onclick = () => $('popup').close();
  $('popup').onclose = () => { $('body').replaceChildren(); };
  async function api(path, data) {
    const options = {cache:'no-store', signal:AbortSignal.timeout(12000)};
    if (data) Object.assign(options,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(data)});
    const res = await fetch('/api/'+path, options);
    if (res.status === 401) location.replace('/login');
    const body = await res.json().catch(() => ({}));
    if (!res.ok) {
      const err = body.detail ?? body.error;
      throw new Error(Array.isArray(err) ? err.map(x => x.msg).join(' / ') : err || '服务请求失败 '+res.status);
    }
    return body;
  }
  // 保留正在输入的编号和弹窗。表格、证据只在内容变化时刷新，切换编号后抛弃迟到的响应。
  function replace(id, html) {
    if ($(id).rendered !== html) {
      $(id).innerHTML = html;
      $(id).rendered = html;
    }
  }
  $('feeds').innerHTML = ['A','B'].map(k => `<article class="feed panel" id="feed${k}">
    <div class="cap"><h2>${k} 站 · ${names[k]}</h2><span class="tag">CAM-${k}</span><span class="status" id="status${k}">连接中</span></div>
    <div class="feed-body"><div class="viewer" id="viewer${k}"><span class="muted">等待采集端上传画面</span>
      <img id="image${k}" hidden alt="${k} 站预览" tabindex="0" role="button"><span id="badge${k}" class="badge"></span></div>
      <div class="line"><span>最近拍摄　<b id="last${k}" class="code"></b></span><span id="time${k}"></span></div>
      <form id="form${k}"><input required autocomplete="off" maxlength="48" id="pid${k}" placeholder="${k==='A'?'输入或扫描工件编号':'输入或扫描同一编号'}" aria-label="${k} 站工件编号">
        ${k==='A'?'<button type="button" id="generate">生成编号</button><button class="primary" id="shootA" disabled>外观拍照</button>':
        '<button id="transfer" disabled>核对移交</button><button class="teal" id="shootB" disabled>尺寸拍照</button>'}
      </form>
    </div></article>`).join('');
  for (const k of ['A','B']) {
    const img = $('image'+k);
    img.onload = () => { img.hidden = false; };
    img.onerror = () => { img.hidden = true; };
    img.onclick = () => modal(k+' 站 · 最近预览帧（非归档原图）',`<img class="full" src="${esc(img.src)}" alt="预览帧">`,true);
    img.onkeydown = e => { if (e.key === 'Enter') img.click(); };
  }
  function renderFeeds() {
    for (const c of state?.cameras || []) {
      const k = c.stage, live = c.online && online;
      $('status'+k).textContent = !online ? '连接中断' : live ? '在线' : '离线';
      $('status'+k).className = 'status '+(live?'online':'offline');
      $('viewer'+k).classList.toggle('stale',!live);
      $('badge'+k).textContent = (c.simulated?'模拟 · ':'')+(live?'实时预览':c.received?'最后一帧':'等待接入');
      $('last'+k).textContent = c.pid || '—';
      $('time'+k).textContent = c.received ? '接收 '+clock(c.received) : '未收到预览';
      const img = $('image'+k);
      if (c.preview_url && c.preview_url !== img.getAttribute('src')) img.src = c.preview_url;
      if (!c.preview_url) img.hidden = true;
      $('shoot'+k).disabled = !canShoot(k) || busy;
    }
    $('transfer').disabled = !online || !admin || busy;
  }
  function metrics(s) {
    const complete = s.ok+s.ng;
    const rate = complete ? (100*s.ok/complete).toFixed(1)+'%' : '—';
    replace('metrics', [['工件总数',s.total,''],['合格',s.ok,'good'],['不合格',s.ng,'bad'],['在检',s.pending,'wait'],
      ['待移交',s.waiting,'accent'],['异常',s.abnormal,s.abnormal?'bad':''],['合格率',rate,'good']]
      .map(([name,value,color]) => `<div class="metric" title="按工件统计，合格率只计已判定工件，待移交计入在检"><strong class="reading ${color}">${value}</strong><span>${name}</span></div>`).join(''));
  }
  function visibleRows() {
    const filter = $('filter').value;
    return (state?.parts || []).filter(p => p.pid.toLowerCase().includes(query.toLowerCase()) && ({
      all:true,pending:!p.verdict,waiting:p.phase==='WAIT_HANDOFF',review:p.phase.endsWith('_REVIEW'),
      ng:p.verdict==='NG',ok:p.verdict==='OK',abnormal:abnormal(p)
    })[filter]);
  }
  function list() {
    const rows = visibleRows();
    replace('rows',rows.map(p => `<tr data-pid="${esc(p.pid)}" class="${state.detail?.pid===p.pid?'selected':''}">
      <td><button class="link code" title="${esc(p.pid)}">${esc(p.pid)}</button></td><td>${result(p.a)}</td><td>${result(p.b)}</td>
      <td>${phase(p)}</td><td class="muted code" title="${date(p.updated)}">${date(p.updated).slice(5)}</td></tr>`).join(''));
    $('empty').hidden = !!rows.length;
    $('empty').textContent = state?.stats.total ? '未找到记录，较早工件请按完整编号查询' : '在 A 站输入编号并拍照，开始第一件检测';
    $('count').textContent = `显示 ${rows.length} 件　·　最近 100 件及待移交、已移交待拍工件`;
    $('export').disabled = !rows.length;
  }
  const button = (act,label,cls='',disabled=false) => `<button data-action="${act}" class="${cls}" ${disabled?'disabled':''}>${label}</button>`;
  function proof(d,k) {
    const t = d.tasks.find(t => t.stage===k);
    const photo = t?.image_url ? `<button class="thumb" data-photo="${t.task_id}" title="查看归档原图"><img src="${t.thumbnail_url}" alt="${k} 站归档"></button>` : '<span class="thumb">未归档</span>';
    const verdict = t?.verdict ? result(t.verdict)+' · 人工' : t ? progress[t.status] : '未拍摄';
    return `<div class="proof">${photo}<div><strong>${k} · ${names[k]}</strong><p>${verdict}</p>
      <p class="sub">${t?'第 '+t.attempt+' 次　'+clock(t.captured_at):k==='B'&&d.a==='NG'?'无需流转':'等待上道工序'}</p></div></div>`;
  }
  const measures = t => t.measurements.map(m => `<p class="tip ${m.value>=m.lower&&m.value<=m.upper?'good':'bad'}">${esc(m.name)}　${m.value} ${esc(m.unit)}　允许范围 ${m.lower} 至 ${m.upper} ${esc(m.unit)}</p>`).join('');
  function detail(d) {
    $('current').textContent = d?.pid || '';
    if (!d) return replace('detail','<p class="hint">选择工件，查看两站照片、判定和流转过程</p>');
    const t = d.tasks[0], actions = [];
    if (admin && online) {
      if (d.phase.endsWith('_REVIEW')) actions.push(button('review',t.stage==='A'?'复核外观':'录入尺寸','primary'));
      if (d.phase==='WAIT_HANDOFF') actions.push(button('transfer','核对移交','teal'));
      if (d.phase==='WAIT_B') actions.push(button('shootB','尺寸拍照','teal',!canShoot('B')));
      if (d.phase==='A_NG' && d.disposition!=='confirmed') actions.push(button('dispose','登记人工处置','danger'));
      if (!['queued','claimed'].includes(t.status) && d.disposition!=='confirmed' && t.stage===(d.handed?'B':'A'))
        actions.push(button('retake',t.stage+' 站复拍','',!canShoot(t.stage)));
    }
    const notes = ['A','B'].map(k=>d.tasks.find(x=>x.stage===k)).filter(Boolean).map(x=>
      (x.error ? `<p class="tip bad">${esc(x.error)}</p>` : '') + (x.note ? `<p class="tip muted">${x.stage} 站　${esc(x.note)}</p>` : '')+measures(x)).join('');
    replace('detail',`<div class="summary">${phase(d)}${button('history','查看全部 '+d.tasks.length+' 次采集','link')}</div>
      <div class="proofs">${proof(d,'A')}${proof(d,'B')}</div>${notes}
      <div class="actions">${actions.join('')}</div><ol class="timeline">${d.events.map(e=>
        `<li><time title="${date(e.time)}">${clock(e.time)}</time>${esc(e.text)}<span class="sub spacer">${esc(e.actor)}</span></li>`).join('')}</ol>`);
  }
  async function refresh() {
    const rev = ++version;
    try {
      const data = await api('v2/board'+(selected?'?pid='+encodeURIComponent(selected):''));
      if (rev !== version) return;
      state = data;
      online = true;
      $('station').textContent = '工位 '+data.station;
      $('mode').hidden = !data.demo;
      $('mode').textContent = '模拟联调 · 独立数据库';
      $('net').className = 'online';
      $('net').textContent = '接收端已连接';
      $('warning').hidden = admin;
      $('warning').textContent = '只读账号，拍照与审核需要管理员登录。';
      metrics(data.stats);
      renderFeeds();
      list();
      detail(data.detail);
    } catch (e) {
      if (rev !== version) return;
      online = false;
      $('net').className = 'offline';
      $('net').textContent = '连接异常';
      $('warning').hidden = false;
      $('warning').textContent = '数据已暂停更新，正在重连。'+e.message;
      renderFeeds();
      if (state) detail(state.detail);
    }
  }
  // 提交绑定到打开弹窗时的工件、采集任务。服务端还会重查版本和该工件是否允许当前操作。
  async function write(path, payload, msg) {
    if (busy) return;
    if (!online || !admin) return notify('当前连接或账号不可写入');
    busy = true;
    renderFeeds();
    try {
      await api('v2/'+path,payload);
      if ($('popup').open) $('popup').close();
      selected = payload.pid;
      query = $('search').value = '';
      $('filter').value = 'all';
      if (path==='tasks') $('pid'+payload.stage).value = '';
      if (path==='handoffs') $('pidB').value = selected;
      notify(selected+'　'+msg);
    } catch(e) {
      notify(e.message+'。请先核对最新记录再重试。');
    } finally {
      busy = false;
      await refresh();
    }
  }
  function capture(pid, stage, retake=false, previous_task=null) {
    if (!canShoot(stage)) return notify(stage+' 站暂不可拍照，请检查设备连接和权限');
    write('tasks',{pid,stage,retake,previous_task,request_id:uuid()},stage+' 站任务已发送，等待采集端回传');
  }
  function confirmShot(d, retake) {
    const stage = d.handed?'B':'A';
    modal(`${d.pid} · ${stage} 站${retake?'复拍':'拍照'}`,`<p>请确认实物编号与当前工件一致，并已放在${stage}站相机下。</p>
      ${retake?'<p class="notice tip">复拍后需重新判定，之前的结果和照片会保留在采集历史中。</p>':''}
      <div class="actions"><button class="primary" id="send">确认${retake?'复拍':'尺寸拍照'}</button></div>`);
    $('send').onclick = () => {
      const p = state.parts.find(p => p.pid === d.pid);
      if (!p || p.current_task !== d.current_task || p.phase !== d.phase) return notify('记录已更新，请关闭并重新核对');
      capture(d.pid,stage,retake,d.current_task);
    };
  }
  function transfer(d, scanned='') {
    modal('人工移交 · '+d.pid,`<form id="check"><p>外观已通过。请将实物送到 B 站，核对并输入或扫描工件编号。</p>
      <input required autocomplete="off" maxlength="48" aria-label="确认工件编号" placeholder="核对实物上的编号" value="${esc(scanned)}" id="checkPid">
      <div class="actions"><button class="teal">确认 B 站已收到</button></div></form>`);
    $('check').onsubmit = e => {
      e.preventDefault();
      if ($('checkPid').value.trim() !== d.pid) return notify('编号不一致，请核对实物');
      write('handoffs',{pid:d.pid,task_id:d.current_task},'已移交，请在 B 站拍照');
    };
  }
  $('generate').onclick = () => { $('pidA').value = 'P-'+date(Date.now()/1000).replace(/\D/g,'')+'-'+uuid().slice(0,4).toUpperCase(); };
  $('formA').onsubmit = e => {
    e.preventDefault();
    const pid = $('pidA').value.trim();
    if (!code(pid)) return notify('编号以字母或数字开头，仅可含字母、数字、点、短横线和下划线');
    capture(pid,'A');
  };
  $('formB').onsubmit = async e => {
    e.preventDefault();
    const pid = $('pidB').value.trim(), shooting = e.submitter?.id==='shootB';
    if (!code(pid)) return notify('请核对 A 站编号');
    selected = pid;
    await refresh();
    const d = state?.detail;
    if (!online || d?.pid !== pid) return notify('找不到该编号，请先核对 A 站记录');
    if (shooting && d.phase==='WAIT_B') return confirmShot(d,false);
    if (!shooting && d.phase==='WAIT_HANDOFF') return transfer(d,pid);
    notify('工件当前状态为“'+labels[d.phase]+'”，请按同件追溯区提示操作');
  };
  function measurementInput() {
    const row = document.createElement('div');
    row.className = 'measure';
    row.innerHTML = [['name','测量项'],['value','实测'],['unit','单位'],['lower','下限'],['upper','上限']]
      .map(([key,label])=>`<label>${label}<input name="${key}" required ${key==='unit'?'maxlength="24" value="mm"':key==='name'?'maxlength="80"':'type="number" step="any"'}></label>`).join('')+
      '<button type="button" aria-label="删除测量项">×</button>';
    $('measures').append(row);
    row.querySelector('button').onclick = () => {
      if ($('measures').childElementCount===1) return notify('至少保留一个测量项');
      row.remove();
      predict();
    };
    predict();
  }
  function readings() {
    return [...$('measures').children].map(row=>Object.fromEntries([...row.querySelectorAll('input')].map(i=>
      [i.name, i.type==='number'?i.valueAsNumber:i.value.trim()])));
  }
  function predict() {
    const rows = readings();
    const valid = rows.every(r => r.name && r.unit && Number.isFinite(r.value) && r.lower<=r.upper);
    const verdict = valid ? (rows.every(r=>r.value>=r.lower && r.value<=r.upper)?'OK':'NG') : '';
    $('predict').textContent = !valid?'请填齐实测值和上下限，下限需小于或等于上限':verdict==='OK'?'全部在公差范围内 · 合格':'存在超差项 · 不合格';
    $('predict').className = 'tip '+tone(verdict);
    $('accept').disabled = !valid;
    return verdict;
  }
  function review(d) {
    const t = d.tasks[0], a = t.stage==='A';
    modal(d.pid+' · '+names[t.stage]+'人工复核',`<form id="review">
      <a href="${t.image_url}" target="_blank" rel="noopener"><img class="evidence" src="${t.image_url}" alt="归档原图"><span class="sub">第 ${t.attempt} 次拍摄 · ${date(t.captured_at)} · 点击查看原图</span></a>
      ${a?'':`<p class="sub">手工录入量具读数和公差，上下限均含边界。</p><div id="measures"></div>
      <div class="actions"><span id="predict"></span><button type="button" id="add">＋ 测量项</button></div>`}
      <textarea id="note" aria-label="复核备注" maxlength="2000" placeholder="填写复核依据或异常说明（选填）"></textarea>
      <div class="actions">${a?'<button class="danger" value="NG">外观不合格</button><button class="teal" value="OK">外观通过</button>':'<button class="teal" id="accept">确认尺寸判定</button>'}</div>
    </form>`);
    if (!a) {
      $('add').onclick = () => { if ($('measures').childElementCount<100) measurementInput(); };
      $('measures').oninput = predict;
      measurementInput();
    }
    $('review').onsubmit = e => {
      e.preventDefault();
      const verdict = a ? e.submitter?.value : predict();
      if (!verdict) return;
      write('reviews',{pid:d.pid,task_id:t.task_id,verdict,measurements:a?[]:readings(),note:$('note').value.trim()},'判定已保存');
    };
  }
  function dispose(d) {
    modal('人工处置 · '+d.pid,`<form id="disposal">
      <p class="notice">此操作仅登记现场处置结果，不会控制机械臂。请按实际情况确认。</p>
      <textarea id="note" maxlength="2000" aria-label="处置备注" placeholder="处置人、异常原因等"></textarea>
      <div class="actions"><button class="danger" value="failed">处置失败</button><button class="teal" value="confirmed">已人工剔除</button></div></form>`);
    $('disposal').onsubmit = e => {
      e.preventDefault();
      if (e.submitter) write('dispositions',{pid:d.pid,task_id:d.current_task,status:e.submitter.value,note:$('note').value.trim()},'处置已登记');
    };
  }
  function history(d) {
    modal(d.pid+' · 全部采集记录',d.tasks.map(t=>`<section>
      <div class="summary"><h3>${t.stage} 站 · 第 ${t.attempt} 次${t.simulated?'（模拟）':''}</h3>${t.verdict?result(t.verdict):progress[t.status]}</div>
      <p class="sub">${date(t.captured_at||t.created)}　${esc(t.camera_id)}　${esc(t.task_id)}</p>
      ${t.image_url?`<a href="${t.image_url}" target="_blank" rel="noopener"><img class="evidence" src="${t.thumbnail_url}" alt="点击查看原图">查看归档原图 ↗</a>`:''}
      ${t.reviewer?`<p class="sub">人工复核　${esc(t.reviewer)}　${date(t.reviewed_at)}</p>`:''}
      ${measures(t)}<p>${esc(t.error||t.note)}</p></section>`).join(''));
  }
  $('detail').onclick = e => {
    const b = e.target.closest('button'), d = state?.detail;
    if (!b || !d) return;
    if (b.dataset.photo) {
      const t = d.tasks.find(x=>x.task_id===b.dataset.photo);
      if (t) modal(d.pid+' · '+t.stage+' 站归档原图',`<a href="${t.image_url}" target="_blank" rel="noopener"><img class="full" src="${t.image_url}" alt="点击原图新窗口查看"></a><p class="sub">${date(t.captured_at)} · 第 ${t.attempt} 次 · 点击放大</p>`,true);
      return;
    }
    const act = {review,dispose,history,transfer,shootB:p=>confirmShot(p,false),retake:p=>confirmShot(p,true)}[b.dataset.action];
    if (act) act(d);
  };
  $('connections').onclick = () => {
    if (!state) return notify('等待接收端连接');
    modal('设备与接口状态',state.cameras.map(c=>`<section><h3>${c.camera_id} · ${names[c.stage]}　<span class="${c.online&&online?'online':'offline'}">${c.online&&online?'在线':'离线'}</span></h3>
      <p>${c.simulated?'模拟采集':'相机采集'}　最近接收 ${date(c.received)}</p></section>`).join('')+
      '<section><h3>预留接口</h3><p class="sub">缺陷与尺寸算法、语音智能体、机械臂、自动质检报告均未接入。待判定的照片需要人工复核。</p></section>');
  };
  $('filter').onchange = list;
  $('lookup').onsubmit = async e => {
    e.preventDefault();
    query = $('search').value.trim();
    if (code(query)) selected = query;
    else selected = '';
    await refresh();
    if (state && !state.detail && visibleRows().length) {
      selected = visibleRows()[0].pid;
      await refresh();
    }
  };
  $('search').oninput = () => { if (!$('search').value) { query=''; list(); } };
  $('rows').onclick = e => {
    const row = e.target.closest('[data-pid]');
    if (!row) return;
    selected = row.dataset.pid;
    refresh();
    if (matchMedia('(max-width:1060px)').matches) $('trace').scrollIntoView({behavior:'smooth',block:'nearest'});
  };
  $('export').onclick = () => {
    const rows = [['工件编号','外观','尺寸','当前状态','人工处置','更新时间','环境'], ...visibleRows().map(p=>
      [p.pid,p.a,p.b,labels[p.phase],disposal[p.disposition],date(p.updated),state.demo?'模拟':'正式'])];
    const csv = rows.map(row=>row.map(x=>'"'+String(x??'').replaceAll('"','""')+'"').join(',')).join('\r\n');
    const a = document.createElement('a');
    a.href = URL.createObjectURL(new Blob(['\ufeff',csv],{type:'text/csv;charset=utf-8'}));
    a.download = '双工位流转-'+date(Date.now()/1000).slice(0,10)+'.csv';
    a.click();
    setTimeout(()=>URL.revokeObjectURL(a.href),1000);
  };
  async function poll() {
    try {
      const user = (await api('auth/me')).user;
      admin = user.role==='admin';
      $('backups').hidden = !admin;
      $('user').textContent = user.username;
    } catch(e) {
      $('warning').hidden = false;
      $('warning').textContent = '正在重连登录会话。'+e.message;
      setTimeout(poll,3000);
      return;
    }
    async function tick() {
      if (!busy) await refresh();
      setTimeout(tick, document.hidden?5000:1200);
    }
    tick();
  }
  setInterval(()=>{ $('clock').textContent = date(Date.now()/1000); },1000);
  poll();
})();

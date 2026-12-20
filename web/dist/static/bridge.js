/* 保留原版 DOM 和请求路径。所有工位数据取自当前登录会话。 */
'use strict';
const bridge = {
    sources: [], camera: '', mode: '', revision: 0, open: false, muted: false,
    events: null, timer: null, fetching: null, queued: false, online: false,
    sensors: {}, modelURL: '', modelRevision: 0, needBoard: false, queuedBoard: false
};
function stateLabel(state) {
    return state === 1 ? '合格' : state === 0 ? '不合格' : '待判定';
}
function stateStyle(state) {
    return state === 1 ? 'ok' : state === 0 ? 'ng' : 'pending';
}
function mediaURL(raw) {
    if (!raw || typeof raw !== 'string') return '';
    try {
        const url = new URL(raw, location.origin + '/');
        return url.origin === location.origin && /^https?:$/.test(url.protocol)
          && !url.username && !url.password && !url.pathname.startsWith('//')
          ? url.pathname + url.search : '';
    } catch { return ''; }
}
function ageText(value) {
    if (!Number.isFinite(value)) return '';
    if (value < 60) return Math.floor(value) + ' 秒前';
    if (value < 3600) return Math.floor(value/60) + ' 分钟前';
    if (value < 86400) return Math.floor(value/3600) + ' 小时前';
    return Math.floor(value/86400) + ' 天前';
}
function telemetry(values) {
    bridge.sensors = values || {};
    const items = [
        ['c-takt','takt_s','s'], ['t-temp','temperature_c','℃'],
        ['t-hum','humidity_pct','%RH'], ['t-lux','illuminance_lux','lx'],
        ['t-speed','line_speed_mps','m/s'], ['t-pressure','pressure_mpa','MPa']
    ];
    for (const [id, key, unit] of items) {
        const el = document.getElementById(id);
        const v = bridge.sensors[key];
        const has = v && v.value !== null && v.value !== '' && Number.isFinite(Number(v.value));
        const current = has && v.online && bridge.online;
        const reading = has ? v.value + ' ' + unit : '';
        el.textContent = !has ? '未上报' : current ? reading : (bridge.online ? '离线 · ' : '历史 · ') + reading;
        el.title = has ? [v.device_id,ageText(v.age_s)].filter(Boolean).join(' · ') : '';
        el.classList.toggle('hi',!!has && !current);
    }
}
function updateLinkState(connected) {
    bridge.online = connected;
    const el = document.getElementById('linkState');
    el.textContent = connected ? (bridge.events && bridge.events.readyState===1 ? '事件推送已连接' : '轮询同步') : '同步中断，正在重试';
    el.classList.toggle('down', !connected);
}
// 同一小段时间多台采集电脑可能同时上报。合并通知，业务事件优先于单纯的帧更新。
function queueRefresh(cameraOnly=false) {
    if (cameraOnly !== true) bridge.needBoard = true;
    if (bridge.timer !== null) return;
    bridge.timer = setTimeout(() => {
        const only = !bridge.needBoard;
        bridge.needBoard = false;
        bridge.timer = null;
        refreshData(only);
    }, 100);
}
function openEvents() {
    if (!window.EventSource || bridge.events) return;
    try {
        const src = bridge.events = new EventSource('/api/v1/events');
        src.onmessage = event => {
            let cameraOnly = false;
            try {
                const msg = JSON.parse(event.data);
                cameraOnly = msg.kind === 'frame' && !msg.pid && msg.station === bridge.station;
            } catch { /* 无法识别的通知按完整看板重新同步。 */ }
            queueRefresh(cameraOnly);
        };
        src.onopen = () => queueRefresh();
        src.onerror = () => { if (bridge.online) updateLinkState(true); };
    } catch { /* 浏览器无法建立事件流时沿用原周期轮询。 */ }
}
function refreshData(cameraOnly=false) {
    // 共用一个在途请求，避免旧快照晚到后覆盖刚收到的图。定时整页轮询继续兜底。
    cameraOnly = cameraOnly === true && !!bridge.station && bridge.online;
    if (bridge.fetching) {
        bridge.queued = true;
        if (!cameraOnly) bridge.queuedBoard = true;
        return bridge.fetching;
    }
    const controller = new AbortController();
    const timeout = setTimeout(() => controller.abort(), 8000);
    const target = PICK_PID;
    const url = cameraOnly ? '/api/v1/cameras/live' :
        target == null ? '/api/data' : '/api/data?' + new URLSearchParams({pid:target});
    bridge.fetching = fetch(url, {credentials:'same-origin',cache:'no-store',signal:controller.signal})
        .then(async res => {
            if (res.status === 401) {
                bridge.events?.close(); location.assign('/login'); return;
            }
            if (res.status === 304) {updateLinkState(true);return;}
            if (!res.ok) throw new Error('数据请求失败');
            const data = await res.json();
            // 在预构建页面中从会话加载身份。另一标签页切换账号后清空旧的选中状态。
            if (bridge.station && bridge.station !== data.station) {
                location.replace('/'); return;
            }
            if (cameraOnly) {
                if (!Array.isArray(data.cameras)) throw new Error('相机列表异常');
                updateLinkState(true);
                updateCameras(data.cameras);
                return;
            }
            if (!data.stat || !Array.isArray(data.part_list)) throw new Error('返回值异常');
            bridge.station = data.station;
            document.getElementById('stationId').textContent = data.station;
            document.getElementById('navStation').textContent = '工位 · ' + data.station;
            const badge = document.getElementById('demoLabel');
            if (badge) badge.hidden = !data.demo;
            if (data.username) {
                document.querySelector('.tn-user b').textContent = data.username;
                document.querySelector('.tn-avatar').textContent = data.username[0];
            }
            updateLinkState(true);
            telemetry(data.sensors);
            updateCameras(data.cameras || []);
            if (target !== PICK_PID) {bridge.queued=true;return;}
            renderData(data);
        }).catch(err => {
            if (cameraOnly) { bridge.queued = bridge.queuedBoard = true; return; }
            updateLinkState(false);
            telemetry(bridge.sensors);
            cameraStatus();
            console.warn('检测数据同步失败', err);
        }).finally(() => {
            clearTimeout(timeout);bridge.fetching = null;
            if (bridge.queued) {
                const only = !bridge.queuedBoard;
                bridge.queued = bridge.queuedBoard = false;
                queueRefresh(only);
            }
        });
    return bridge.fetching;
}
function selectedCamera() {
    return bridge.sources.find(c=>c.camera_id===bridge.camera);
}
function updateCameras(cameras) {
    bridge.sources = Array.isArray(cameras) ? cameras : [];
    const pick = document.getElementById('cameraPick');
    const list = bridge.sources.map(c=>c.camera_id);
    const key = JSON.stringify(list);
    if (pick.dataset.ids !== key) {
        const old = bridge.camera;
        if (!selectedCamera()) bridge.camera = (bridge.sources.find(c=>c.online) || bridge.sources[0])?.camera_id || '';
        pick.replaceChildren(...(list.length ? list.map(id=>new Option(id,id)) : [new Option('等待上传','')]));
        pick.value = bridge.camera;
        pick.dataset.ids = key;
        pick.disabled = !list.length;
        if (old!==bridge.camera && bridge.open) { bridge.revision++;bridge.open=false;bridge.mode=''; }
    }
    cameraStatus();
}
function cameraStatus(error) {
    const c = selectedCamera();
    const source = c ? mediaURL(c.url) : '';
    const stream = document.getElementById('camStream');
    const hint = document.getElementById('camHint');
    const btn = document.getElementById('camToggle');
    const state = document.getElementById('camStatus');
    if (bridge.mode==='server' && !c?.online) {
        bridge.mode='';bridge.open=false;stream.onerror=null;
    }
    const active = bridge.mode==='server';
    const preview = !active && !bridge.muted && !!source;
    const online = !!c?.online && bridge.online;
    if (!active) {
        if (preview) {
            if (stream.getAttribute('src')!==source) stream.src=source;
        } else stream.removeAttribute('src');
    }
    stream.classList.toggle('on',active || preview);
    document.getElementById('monitorBox').classList.toggle('cam-live',active || preview);
    btn.textContent = active ? '关闭摄像头' : '开启摄像头';
    btn.classList.toggle('live',active);
    state.textContent = !c ? '未接入' : !bridge.online ? '同步中断' : c.online ? '在线' : '离线';
    state.className = online ? 'ok' : 'pending';
    hint.textContent = error || (active && online ? '服务端画面' :
        preview || active ? [online ? '实时预览' : '历史快照',ageText(c?.age_s)].filter(Boolean).join(' · ') :
        bridge.muted ? '已关闭' : '等待相机上传');
    hint.classList.toggle('warn',!!error || !online);
    const big=document.getElementById('bigCam');
    if (big) {
        if(active || preview) {
            if (big.src!==stream.src) big.src=stream.src;
        }else big.removeAttribute('src');
        big.classList.toggle('on',active||preview);
        big.parentElement.classList.toggle('cam-live',active||preview);
        document.getElementById('sheetSub').textContent = [bridge.camera,hint.textContent].filter(Boolean).join(' · ');
    }
}
async function startServerCam() {
    const rev=++bridge.revision, id=bridge.camera;
    bridge.muted=false;
    try {
        const query = new URLSearchParams(id ? {camera_id:id} : {});
        const r = await fetch('/camera/on?'+query,{method:'POST',credentials:'same-origin'});
        const j = await r.json();
        if (rev!==bridge.revision || id!==bridge.camera) return;
        if (!r.ok || !j.ok) {cameraStatus(j.error || j.status?.error || '服务端暂无画面');return;}
        bridge.mode='server';bridge.open=true;
        const img=document.getElementById('camStream');
        img.onerror=()=>{
            if(rev===bridge.revision && bridge.mode==='server'){
                bridge.mode='';bridge.open=false;img.onerror=null;cameraStatus('画面中断');
            }
        };
        img.src='/video_feed?'+query+'&ts='+Date.now();
        cameraStatus();
    } catch { if (rev===bridge.revision) cameraStatus('服务端暂不可用'); }
}
function stopCamAll(){
    const id=bridge.camera;
    bridge.revision++;
    bridge.open=false;bridge.muted=true;bridge.mode='';
    document.getElementById('camStream').onerror=null;
    cameraStatus();
    return fetch('/camera/off?'+new URLSearchParams({camera_id:id}),{method:'POST',credentials:'same-origin'}).catch(()=>{});
}
function toggleCamera(){if(bridge.open)stopCamAll();else startServerCam();}
function initCameraList(){
    const pick=document.getElementById('cameraPick');
    pick.addEventListener('dblclick', e=>e.stopPropagation());
    pick.addEventListener('change',()=>{
        const id=pick.value, wasOpen=bridge.open;
        if (wasOpen) stopCamAll(); else bridge.revision++;
        bridge.camera=id;bridge.muted=false;
        cameraStatus();
        if (wasOpen) startServerCam();
    });
}
function disposeModel(object) {
    if (!object) return;
    object.traverse(o=>{
        if (o.geometry) o.geometry.dispose();
        const materials=Array.isArray(o.material) ? o.material : [o.material];
        for(const m of materials) if (m) {
            for(const value of Object.values(m)) if (value?.isTexture) value.dispose();
            m.dispose();
        }
    });
}
function modelHint(msg) {
    const el = document.getElementById('modelHint');
    el.textContent=msg;
    el.hidden=!msg;
}
function loadModel(src, fit){
    const url=mediaURL(src);
    if (!renderer || !window.THREE || !THREE.GLTFLoader) {modelHint('3D 视图不可用');return;}
    if (bridge.modelURL===url && url) return;
    bridge.modelURL=url;
    bridge.outline=false;
    bridge.photoFit=false;
    bridge.solidMode=false;
    const source=document.getElementById('modelSource');
    source.textContent = url ? 'GLB · 零件模型' : '照片建模';
    const rev=++bridge.modelRevision;
    if (mesh) {scene.remove(mesh);disposeModel(mesh);mesh=null;}
    ROT_TWEEN=null;
    modelHint(url?'加载模型中…':(fit?.message||'暂无 3D 模型'));
    if (!url) return;
    const failure=()=>{if(rev===bridge.modelRevision)modelHint('模型加载失败');};
    const manager=new THREE.LoadingManager();
    manager.setURLModifier(s=> /^(blob:|data:)/i.test(s) ? s : (mediaURL(s)||'about:blank'));
    new THREE.GLTFLoader(manager).load(url, gltf=>{
        if(rev!==bridge.modelRevision){disposeModel(gltf.scene);return;}
        const bounds=new THREE.Box3().setFromObject(gltf.scene);
        bridge.outline=gltf.asset?.generator==='Inspection2DOutline';
        bridge.photoFit=gltf.asset?.generator==='InspectionPhotoFit';
        if(bridge.outline) source.textContent='单图轮廓示意 · 厚度未测量';
        if(bridge.photoFit) source.textContent='六面实拍拟合 · 非实测尺寸';
        const center=bounds.getCenter(new THREE.Vector3());
        const size=bounds.getSize(new THREE.Vector3());
        const max=Math.max(size.x,size.y,size.z);
        if(!max || !isFinite(max)){disposeModel(gltf.scene);failure();return;}
        gltf.scene.position.sub(center);
        mesh=new THREE.Group();
        mesh.add(gltf.scene);
        mesh.scale.setScalar((bridge.photoFit ? 2.1 : 1.7)/max);
        // 切换零件时恢复初始视角，避免沿用上一个端面的放大倍数。
        resetModel();
        scene.add(mesh);modelHint('');
    }, undefined, failure);
}


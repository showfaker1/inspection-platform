/* 只消费原看板已经收到的相机列表和带版本号的同源 JPEG，不另开数据轮询。 */
(() => {
    'use strict';
    const byId = id => document.getElementById(id);
    let panel, observer, grid, picker, mode, selected, layout, previousFocus;
    const tiles = new Map();

    // 服务器的“多路总览”是虚拟合成图，不算作一台相机。
    const cameras = () => bridge.sources.filter(c => !c.virtual && c.camera_id);
    const status = c => !bridge.online ? '同步中断' : c.online ? '在线' : '离线 · 历史快照';

    function setup() {
        const box = byId('monitorBox');
        if (!box || byId('liveViews')) return;
        const button = document.createElement('button');
        button.id = 'liveViewsBtn';
        button.type = 'button';
        button.className = 'cam-btn';
        button.setAttribute('aria-haspopup', 'dialog');
        button.setAttribute('aria-controls', 'liveViews');
        button.innerHTML = '<span aria-hidden="true"></span>多视图';
        button.addEventListener('click', event => { event.stopPropagation(); open(); });
        button.addEventListener('dblclick', event => event.stopPropagation());
        box.append(button);

        panel = document.createElement('dialog');
        panel.id = 'liveViews';
        panel.setAttribute('aria-labelledby', 'lvTitle');
        // 模板均为静态文本。工位、设备名称和状态使用 textContent，图片经过 mediaURL 校验。
        panel.innerHTML = '<header class="lv-top"><div class="lv-heading">' +
            '<h2 id="lvTitle">实时多视图</h2><span id="lvCount"></span></div>' +
            '<div class="lv-tools"><button type="button" id="lvAll">多路总览</button>' +
            '<button type="button" id="lvSingle">单路分析</button>' +
            '<select id="lvPicker" aria-label="选择分析相机"></select></div>' +
            '<button type="button" id="lvClose" autofocus>关闭 <kbd>Esc</kbd></button></header>' +
            '<div id="lvGrid"></div><footer id="lvNote"></footer>';
        document.body.append(panel);
        grid = byId('lvGrid');
        picker = byId('lvPicker');
        byId('lvClose').onclick = () => panel.close();
        byId('lvAll').onclick = () => { mode = 'all'; refresh(); };
        byId('lvSingle').onclick = () => choose(picker.value);
        picker.onchange = () => choose(picker.value);
        panel.addEventListener('keydown', e => e.stopPropagation());
        panel.addEventListener('close', () => {
            observer.disconnect();
            resetGrid();
            if (previousFocus?.isConnected) previousFocus.focus({preventScroll:true});
        });
        // cameraStatus 在推送和回退同步时更新提示，即使主监控处在 MJPEG 模式也生效。
        observer = new MutationObserver(refresh);
        document.addEventListener('visibilitychange', () => { if (panel.open) refresh(); });
    }

    function open() {
        if (!panel) setup();
        if (!panel || panel.open) return;
        previousFocus = document.activeElement;
        selected = bridge.camera;
        mode = 'auto';
        panel.showModal();
        observer.observe(byId('camHint'), {childList:true, characterData:true, subtree:true});
        refresh();
    }

    function choose(id) {
        selected = id;
        mode = 'single';
        refresh();
    }

    function resetGrid() {
        for (const item of tiles.values()) {
            item.image.onload = item.image.onerror = null;
            item.image.removeAttribute('src');
        }
        tiles.clear();
        grid.replaceChildren();
        layout = '';
    }

    function refresh() {
        if (!panel.open || document.hidden) return;
        const list = cameras();
        const current = list.find(c => c.camera_id === selected) || list.find(c => c.online) || list[0];
        selected = current?.camera_id || '';
        const all = mode === 'all' || (mode === 'auto' && list.length > 1);
        const ids = JSON.stringify(list.map(c => c.camera_id));
        if (picker.dataset.ids !== ids) {
            picker.replaceChildren(...list.map(c => new Option(c.camera_id, c.camera_id)));
            picker.dataset.ids = ids;
        }
        picker.value = selected;
        picker.disabled = !list.length;
        byId('lvSingle').disabled = !list.length;
        byId('lvAll').setAttribute('aria-pressed', String(all));
        byId('lvSingle').setAttribute('aria-pressed', String(!all));
        const count = bridge.online ? list.filter(c => c.online).length + ' / ' + list.length + ' 在线' : '同步中断';
        byId('lvCount').textContent = [bridge.station, count].filter(Boolean).join('  ·  ');
        byId('lvNote').textContent = !list.length ? '接收到图像后将在这里自动显示。' : all
            ? '显示本工位各路相机的最新预览。点击画面查看该相机的二维分析。'
            : '点击完整画面选择放大区域。四格取自同一帧二维预览，不能用于测量深度或判定合格。';
        const key = all ? 'all:' + ids : 'single:' + selected;
        if (layout !== key) {
            resetGrid();
            layout = key;
            grid.scrollTop = 0;
            grid.className = all ? 'lv-all' : 'lv-single';
            grid.dataset.count = String(list.length);
            if (!list.length) {
                grid.innerHTML = '<p class="lv-empty">等待相机上传</p>';
                return;
            }
            for (const item of all ? list : [current]) addCamera(item.camera_id, all);
        }
        for (const camera of list) {
            const tile = tiles.get(camera.camera_id);
            if (!tile) continue;
            tile.state.textContent = status(camera);
            tile.state.classList.toggle('lv-online', !!(camera.online && bridge.online));
            const src = mediaURL(camera.url);
            if (src === tile.src) continue;
            tile.src = src;
            if (!src) {
                tile.image.removeAttribute('src');
                tile.failed('暂无可用预览');
            } else tile.image.src = src;
        }
    }

    function addCamera(id, all) {
        const card = document.createElement(all ? 'button' : 'section');
        card.className = 'lv-card';
        card.innerHTML = '<div class="lv-label"><b></b><span></span></div>' +
            '<div class="lv-stage"><p>正在读取画面…</p><canvas hidden></canvas></div>';
        card.querySelector('b').textContent = all ? id : '完整画面 · ' + id;
        const canvas = card.querySelector('canvas');
        const hint = card.querySelector('p');
        const state = card.querySelector('span');
        const image = new Image();
        grid.append(card);
        if (all) {
            card.type = 'button';
            card.title = '查看单路分析';
            card.onclick = () => choose(id);
        } else {
            // 只在切换到单路分析时创建画布，持续取帧时就地重绘，避免图表闪烁。
            grid.insertAdjacentHTML('beforeend',
                '<section class="lv-card"><div class="lv-label"><b>局部放大</b><span>2× · 点击左上图选区</span></div>' +
                '<div class="lv-stage"><canvas id="lvZoom" hidden></canvas></div></section>' +
                '<section class="lv-card"><div class="lv-label"><b>边缘提取</b><span>Sobel 梯度</span></div>' +
                '<div class="lv-stage"><canvas id="lvEdges" hidden></canvas></div></section>' +
                '<section class="lv-card"><div class="lv-label"><b>灰度直方图</b><span>像素数量</span></div>' +
                '<div class="lv-chart"><canvas id="lvHist" hidden></canvas>' +
                '<div class="lv-axis"><span>0</span><span>64</span><span>128</span><span>192</span><span>255</span></div></div>' +
                '<div class="lv-values"><div>平均灰度<b id="lvMean">—</b></div>' +
                '<div>暗部 ≤ 5<b id="lvDark">—</b></div><div>高光 ≥ 250<b id="lvBright">—</b></div></div></section>');
        }
        // 每个相机的视图有独立选区，点击黑边时不移动选区。
        let focus = [0.5, 0.5];
        if (!all) {
            canvas.style.cursor = 'crosshair';
            canvas.title = '点击要放大的位置';
            canvas.onclick = event => {
                const box = canvas.getBoundingClientRect();
                const scale = Math.min(box.width/canvas.width, box.height/canvas.height);
                const x = (event.clientX-box.left-box.width/2)/(canvas.width*scale)+0.5;
                const y = (event.clientY-box.top-box.height/2)/(canvas.height*scale)+0.5;
                if (x<0 || x>1 || y<0 || y>1) return;
                focus = [x,y];
                zoomAt(canvas, focus);
            };
        }
        function failed(message) {
            canvas.hidden = true;
            hint.hidden = false;
            hint.textContent = message;
            if (!all) {
                for (const id of ['lvZoom','lvEdges','lvHist']) byId(id).hidden = true;
                for (const id of ['lvMean','lvDark','lvBright']) byId(id).textContent = '—';
            }
        }
        image.onerror = () => failed('预览读取失败，等待下一帧');
        image.onload = () => {
            if (!panel.open || !card.isConnected) return;
            const w = image.naturalWidth, h = image.naturalHeight;
            const ctx = prepare(canvas, w, h, !all);
            ctx.drawImage(image, 0, 0);
            hint.hidden = true;
            if (!all) {
                zoomAt(canvas, focus);
                analyse(ctx, w, h);
            }
        };
        tiles.set(id, {state, image, failed});
    }

    function prepare(canvas, w, h, read = false) {
        if (canvas.width !== w || canvas.height !== h) {
            canvas.width = w;
            canvas.height = h;
        }
        canvas.hidden = false;
        return canvas.getContext('2d', {willReadFrequently:read});
    }

    function zoomAt(canvas, focus) {
        const w=canvas.width, h=canvas.height;
        const start = v => Math.min(0.5, Math.max(0, v-0.25));
        prepare(byId('lvZoom'), w, h).drawImage(canvas, w*start(focus[0]), h*start(focus[1]), w/2, h/2, 0, 0, w, h);
    }

    function analyse(ctx, w, h) {
        // 所有统计和 Sobel 算子只作用于当前已解码的预览，原始图像不会被修改或上传。
        const rgba = ctx.getImageData(0, 0, w, h).data;
        const gray = new Uint8Array(w*h), bins = new Uint32Array(256);
        let sum = 0, dark = 0, bright = 0;
        for (let i=0, j=0; i<gray.length; i++, j+=4) {
            const v = (77*rgba[j] + 150*rgba[j+1] + 29*rgba[j+2] + 128) >> 8;
            gray[i] = v;
            bins[v]++;
            sum += v;
            if (v <= 5) dark++;
            if (v >= 250) bright++;
        }
        const edge = prepare(byId('lvEdges'), w, h);
        const pixels = edge.createImageData(w, h);
        for (let y=1; y<h-1; y++) {
            for (let x=1; x<w-1; x++) {
                const i = y*w+x, a = i-w, b = i+w;
                const gx = gray[a+1]-gray[a-1] + 2*(gray[i+1]-gray[i-1]) + gray[b+1]-gray[b-1];
                const gy = gray[b-1]-gray[a-1] + 2*(gray[b]-gray[a]) + gray[b+1]-gray[a+1];
                const v = Math.sqrt(gx*gx+gy*gy);
                const j = i*4;
                pixels.data[j] = pixels.data[j+1] = pixels.data[j+2] = v;
                pixels.data[j+3] = 255;
            }
        }
        edge.putImageData(pixels, 0, 0);
        const chart = prepare(byId('lvHist'), 1024, 320);
        const peak = Math.max(...bins, 1);
        chart.clearRect(0, 0, 1024, 320);
        chart.fillStyle = '#203957';
        for (let y=0; y<320; y+=80) chart.fillRect(0, y, 1024, 1);
        for (let i=0; i<256; i++) {
            chart.fillStyle = i <= 5 || i >= 250 ? '#ffc773' : '#53cbef';
            chart.fillRect(i*4, 320, 4, -320*bins[i]/peak);
        }
        byId('lvMean').textContent = (sum/gray.length).toFixed(1);
        byId('lvDark').textContent = (100*dark/gray.length).toFixed(2) + '%';
        byId('lvBright').textContent = (100*bright/gray.length).toFixed(2) + '%';
    }

    window.openLiveViews = open;
    if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', setup, {once:true});
    else setup();
})();

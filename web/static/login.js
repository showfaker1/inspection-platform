/* 预构建登录页调用同源 Session API，浏览器由 HttpOnly Cookie 维持登录。 */
(() => {
    'use strict';
    const form = document.getElementById('form');
    const message = form.querySelector('.msg');
    const register = document.querySelector('[data-tab="register"]');
    const submit = document.getElementById('submitBtn');
    fetch('/api/auth/options', {cache: 'no-store'})
        .then(r => r.json()).then(options => {
            if (options.dual) {
                const title = '航空零部件 · 双工位质检中心';
                document.title = '登录 · ' + title;
                document.querySelector('.brand h1').textContent = title;
                document.querySelector('.brand p').textContent = 'DUAL-STATION INSPECTION';
                document.querySelector('.tip').textContent = options.simulation
                    ? '模拟联调 · 使用独立数据库，不会修改正式质检记录'
                    : 'B 站接收端 · 登录后可查看外观和尺寸两站的检测记录';
            }
            if (!options.allow_register) return;
            register.style.display = '';
            if (new URLSearchParams(location.search).get('mode') === 'register') switchMode(true);
        }).catch(() => { /* 无法获取配置时只开放登录 */ });
    form.addEventListener('submit', async event => {
        if (event.defaultPrevented) return;
        event.preventDefault();
        if (submit.disabled) return;
        const fields = Object.fromEntries(new FormData(form));
        const path = fields.action === 'register' ? '/api/auth/register' : '/api/auth/login';
        delete fields.action;
        if (path === '/api/auth/login') delete fields.password2;
        submit.disabled = true;
        message.textContent = '';
        try {
            const res = await fetch(path, {
                method:'POST', credentials:'same-origin',
                headers:{'Content-Type':'application/json'}, body:JSON.stringify(fields),
            });
            const data = await res.json();
            if (res.ok && data.ok) location.replace('/');
            else message.textContent = data.error || '登录失败，请检查账号和密码';
        } catch {
            message.textContent = '暂时无法连接服务，请稍后再试';
        } finally {
            submit.disabled = false;
        }
    });
})();

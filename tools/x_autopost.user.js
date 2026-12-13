// ==UserScript==
// @name         Weibo→X 自动发帖（本地队列桥）
// @namespace    http://127.0.0.1:8791/
// @version      1.0.0
// @description  从本机 weibo-x-pipeline 的队列取任务，在 x.com 页面里填框、上传图、点 Post，并把结果写回队列。
// @author       local
// @match        https://x.com/*
// @match        https://twitter.com/*
// @grant        GM_xmlhttpRequest
// @grant        GM_notification
// @connect      127.0.0.1
// @connect      localhost
// @run-at       document-idle
// ==/UserScript==

/*
 * 流程：轮询 /api/xq/next → 有任务就 claim → 在首页 composer 里填文案 + 塞图 →
 *       等 Post 按钮可点 → 点它 → 等 composer 清空 → 回执 /api/xq/finish。
 *
 * 为什么能成：页面自带登录态，不需要 auth_token / ct0，也不需要复刻 GraphQL 签名。
 * 任务已经从服务端 claim 走，两个标签页不会抢到同一条；脚本崩了任务会在
 * 240 秒后自动退回 pending，不会卡死流水线。
 */
(function () {
  'use strict';

  const API = 'http://127.0.0.1:8791';
  const POLL_MS = 5000;
  const UPLOAD_TIMEOUT_MS = 90000;
  const POST_TIMEOUT_MS = 30000;

  let busy = false;

  // ---------- HTTP：优先 GM_xmlhttpRequest（不受 CORS / 混合内容限制） ----------
  function req(method, url, opts) {
    opts = opts || {};
    return new Promise((resolve, reject) => {
      if (typeof GM_xmlhttpRequest === 'function') {
        GM_xmlhttpRequest({
          method,
          url,
          data: opts.body ? JSON.stringify(opts.body) : undefined,
          headers: opts.body ? { 'Content-Type': 'application/json' } : {},
          responseType: opts.responseType || 'text',
          timeout: 20000,
          onload: (r) => {
            if (r.status >= 200 && r.status < 300) {
              if (opts.responseType === 'blob') return resolve(r.response);
              try { resolve(JSON.parse(r.responseText)); }
              catch (e) { resolve({ ok: false, msg: '响应不是 JSON: ' + r.responseText.slice(0, 120) }); }
            } else {
              reject(new Error('HTTP ' + r.status));
            }
          },
          onerror: () => reject(new Error('连不上本机服务 ' + API)),
          ontimeout: () => reject(new Error('本机服务超时')),
        });
      } else {
        const init = { method };
        if (opts.body) {
          init.headers = { 'Content-Type': 'application/json' };
          init.body = JSON.stringify(opts.body);
        }
        fetch(url, init)
          .then((r) => {
            if (!r.ok) throw new Error('HTTP ' + r.status);
            return opts.responseType === 'blob' ? r.blob() : r.json();
          })
          .then(resolve, reject);
      }
    });
  }

  const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

  function log(...a) { console.log('[xq]', ...a); }

  function notify(text) {
    try {
      if (typeof GM_notification === 'function') GM_notification({ title: 'X 自动发帖', text, timeout: 4000 });
    } catch (e) { /* 通知失败不影响主流程 */ }
  }

  // ---------- DOM 定位 ----------
  function composerRoot() {
    // 新版 composer：div[data-composer="v1"]；老版 fallback 到含 textarea 的 form
    return document.querySelector('[data-composer="v1"]')
      || (document.querySelector('textarea[aria-label]') || {}).closest?.('form')
      || null;
  }

  function findTextarea() {
    const root = composerRoot();
    const scope = root || document;
    return scope.querySelector('textarea[aria-label="What\'s happening?"]')
      || scope.querySelector('textarea[aria-label*="happening" i]')
      || scope.querySelector('textarea[aria-label*="reply" i]')
      || scope.querySelector('textarea[aria-multiline="true"]')
      || scope.querySelector('textarea');
  }

  function findSubmit(root) {
    const scope = root || document;
    const btns = Array.from(scope.querySelectorAll('button[data-slot="xds-button"], button[data-testid="tweetButton"], button[role="button"]'));
    return btns.find((b) => {
      const t = (b.innerText || '').trim();
      return (t === 'Post' || t === 'Reply' || t === '发布' || t === '回复') && !b.disabled
        && b.getAttribute('aria-disabled') !== 'true';
    }) || null;
  }

  function findSubmitAny(root) {
    // 找按钮本身（不管是否 disabled），用来判断「还在上传」
    const scope = root || document;
    const btns = Array.from(scope.querySelectorAll('button[data-slot="xds-button"], button[data-testid="tweetButton"]'));
    return btns.find((b) => {
      const t = (b.innerText || '').trim();
      return t === 'Post' || t === 'Reply' || t === '发布' || t === '回复';
    }) || null;
  }

  function findFileInput(root) {
    const scope = root || document;
    return scope.querySelector('input[type="file"][accept*="image"]')
      || scope.querySelector('input[type="file"]');
  }

  // ---------- 写入 React 受控 textarea ----------
  function setReactValue(el, value) {
    const proto = el instanceof HTMLTextAreaElement
      ? window.HTMLTextAreaElement.prototype
      : window.HTMLInputElement.prototype;
    const setter = Object.getOwnPropertyDescriptor(proto, 'value').set;
    el.focus();
    setter.call(el, value);
    // React 16+ 听 input；老版本看 change，两个都发一遍最稳
    el.dispatchEvent(new Event('input', { bubbles: true }));
    el.dispatchEvent(new Event('change', { bubbles: true }));
  }

  // ---------- 塞图：blob → File → DataTransfer → input.files ----------
  async function attachImages(root, urls) {
    const input = findFileInput(root);
    if (!input) throw new Error('找不到上传控件 input[type=file]');
    const dt = new DataTransfer();
    for (let i = 0; i < urls.length; i++) {
      const blob = await req('GET', urls[i], { responseType: 'blob' });
      const ext = (blob.type.split('/')[1] || 'jpg').replace('jpeg', 'jpg');
      dt.items.add(new File([blob], `img${i + 1}.${ext}`, { type: blob.type || 'image/jpeg' }));
    }
    input.files = dt.files;
    input.dispatchEvent(new Event('change', { bubbles: true }));
  }

  // 等上传完成：按钮从 disabled 变可用，且页面里没有进度条
  async function waitUploadDone(root) {
    const t0 = Date.now();
    while (Date.now() - t0 < UPLOAD_TIMEOUT_MS) {
      const btn = findSubmitAny(root);
      const uploading = root && root.querySelector('[role="progressbar"], [data-testid="progressBar"]');
      if (btn && !btn.disabled && btn.getAttribute('aria-disabled') !== 'true' && !uploading) return true;
      await sleep(400);
    }
    return false;
  }

  // ---------- 找刚发出去的推文链接 ----------
  function findLatestTweetUrl(snippet) {
    const arts = Array.from(document.querySelectorAll('article[data-testid="tweet"], article'));
    for (const a of arts.slice(0, 12)) {
      const text = (a.innerText || '');
      if (snippet && !text.includes(snippet)) continue;
      const link = a.querySelector('a[href*="/status/"]');
      if (link) return new URL(link.getAttribute('href'), location.origin).href;
    }
    return '';
  }

  function findErrorToast() {
    const el = document.querySelector('[role="alert"], [data-testid="toast"]');
    if (!el) return '';
    const t = (el.innerText || '').trim();
    return /error|failed|too many|rate|不能|失败|过于频繁/i.test(t) ? t.slice(0, 200) : '';
  }

  // ---------- 主流程 ----------
  async function handleJob(job) {
    const root0 = composerRoot();
    const isReply = !!job.reply_to;

    // 回复任务：得先到那条推文页面上才有 reply composer
    if (isReply && !location.pathname.includes('/status/' + job.reply_to)) {
      location.href = 'https://x.com/i/status/' + job.reply_to;
      await sleep(4000);          // 页面会整体跳转，这里只是兜底
      return { pending: true };
    }
    // 没有 composer（比如停在搜索页）→ 回首页
    if (!root0 || !findTextarea()) {
      if (!location.pathname.startsWith('/home')) {
        location.href = 'https://x.com/home';
        await sleep(4000);
        return { pending: true };
      }
    }

    const root = composerRoot();
    const ta = findTextarea();
    if (!ta) return { ok: false, error: '页面上找不到发帖输入框（需要停在 x.com 首页）' };

    setReactValue(ta, job.text || '');
    await sleep(600);

    if (job.image_urls && job.image_urls.length) {
      try {
        await attachImages(root, job.image_urls);
      } catch (e) {
        return { ok: false, error: '上传图片失败: ' + e.message };
      }
      const done = await waitUploadDone(root);
      if (!done) return { ok: false, error: '图片上传超时（90s）' };
    }

    const btn = findSubmit(root);
    if (!btn) return { ok: false, error: 'Post 按钮不可点（文案为空或图还在上传）' };

    // React 按钮有时不认裸 click，补一套完整指针事件
    const r = btn.getBoundingClientRect();
    const init = { bubbles: true, cancelable: true, clientX: r.left + r.width / 2, clientY: r.top + r.height / 2, button: 0 };
    btn.dispatchEvent(new PointerEvent('pointerdown', init));
    btn.dispatchEvent(new MouseEvent('mousedown', init));
    btn.dispatchEvent(new PointerEvent('pointerup', init));
    btn.dispatchEvent(new MouseEvent('mouseup', init));
    btn.click();

    // 等 composer 清空 = 发送成功
    const t0 = Date.now();
    while (Date.now() - t0 < POST_TIMEOUT_MS) {
      const err = findErrorToast();
      if (err) return { ok: false, error: err };
      const cur = findTextarea();
      if (!cur || (cur.value || '').trim() === '') {
        await sleep(1500);
        const snippet = (job.text || '').split('\n')[0].slice(0, 12);
        return { ok: true, url: findLatestTweetUrl(snippet) };
      }
      await sleep(500);
    }
    return { ok: false, error: '点了 Post 但输入框一直没清空，可能被限流或弹了确认框' };
  }

  async function tick() {
    if (busy) return;
    busy = true;
    try {
      const r = await req('GET', API + '/api/xq/next');
      const job = r && r.job;
      if (!job) return;
      log('取到任务', job.id, (job.text || '').slice(0, 30));
      let res;
      try {
        res = await handleJob(job);
      } catch (e) {
        res = { ok: false, error: '脚本异常: ' + (e && e.message) };
      }
      if (res && res.pending) {
        // 页面跳转中，任务已被 claim，让它 240s 后自动退回 pending
        log('页面跳转中，稍后重试');
        return;
      }
      await req('POST', API + '/api/xq/finish', {
        body: { id: job.id, ok: !!res.ok, url: res.url || '', error: res.error || '' },
      });
      log(res.ok ? '已发送 ' + (res.url || '') : '失败 ' + res.error);
      notify(res.ok ? '已发送' : '失败：' + res.error);
    } catch (e) {
      // 本机服务没起就静默，别刷屏
      if (!String(e && e.message).includes('连不上')) log('轮询出错', e && e.message);
    } finally {
      busy = false;
    }
  }

  setInterval(tick, POLL_MS);
  setTimeout(tick, 3000);
})();

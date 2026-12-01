/* 首页兜底与启动诊断。
 *
 * 构建时原样内联进 index.html 的 <head>，排在主程序之前（web/vite.config.js 的
 * yvruc-boot 插件）。CSP 的 script-src 按这段文字的 sha256 放行，改了这个文件
 * 要同步改 web/nginx-shared.conf 里的 hash，构建会算好正确的值并拦下对不上的。
 *
 * 做三件事：
 *   1. 主程序没跑起来时不留白屏：页面加载完几秒仍没挂载（或总共等了 20 秒），
 *      显示「页面加载失败」和重新加载按钮。重新加载给首页地址带一个随机参数
 *      _r，绕开缓存；带着 _r 进来又失败的，提示换浏览器打开。
 *   2. 记下启动过程：哪些脚本和样式加载成功、失败，报错（比主程序更早挂上，
 *      资源加载失败用捕获阶段收），时间线，来源页，浏览器支持什么。失败时报到
 *      /api/client-errors（kind=boot），后端照常脱敏和限频。
 *   3. 地址带 ?debug=1 时在页面底部显示这些诊断，可复制，在微信里也能看。
 *
 * 主程序挂载后调 window.__yvrucBoot.mounted()（web/src/main.js），这里就停表。
 *
 * 写法限于 ES5：它要在主程序跑不起来的老内核上照样能跑，不能用箭头函数、
 * let/const、模板字符串。诊断里不放个人信息：不读 cookie 和本地存储，本站
 * 地址只留第一段路径，查询串一律去掉。
 */
(function () {
  'use strict';
  var w = window, d = document, loc = location;
  var t0 = Date.now();
  var AFTER_LOAD = 4000;   // 页面 load 之后再等这么久
  var HARD = 20000;        // 从打开算起最多等这么久
  var MAX_TEXT = 8000;

  var events = [];
  var errors = [];
  var loaded = {};
  var st = { mounted: false, failed: false, reason: '', loadAt: 0, mountAt: 0, retried: false };
  var debug = /[?&]debug=1(&|$)/.test(loc.search);
  var timer = null, failBox = null, debugBox = null, debugText = null;

  function now() { return Date.now() - t0; }
  function note(ev) { if (events.length < 80) events.push(now() + 'ms ' + ev); }
  function pushErr(text) { if (errors.length < 20) errors.push(now() + 'ms ' + String(text).slice(0, 1500)); }

  // 地址只留路径：本站的只留第一段（/checkin/xxx 里的 xxx 是签到码），外站的
  // 留主机和路径；查询串都去掉
  function shortPath(p) {
    var parts = String(p || '/').split('/');
    return parts.length > 2 && parts[2] ? '/' + parts[1] + '/…' : String(p || '/');
  }
  function where(url) {
    if (!url) return '';
    try {
      var a = d.createElement('a');
      a.href = url;
      var p = a.pathname.charAt(0) === '/' ? a.pathname : '/' + a.pathname;
      if (a.host === loc.host) return p.indexOf('/assets/') === 0 ? p : shortPath(p);
      return a.protocol + '//' + a.host + p;
    } catch (e) {
      return '?';
    }
  }

  // 上一次「重新加载」带来的 _r：记下这是重试，再从地址栏里去掉，主程序看不到它
  var cleaned = loc.search.replace(/([?&])_r=[^&]*(&|$)/, function (all, pre, post) {
    return post ? pre : '';
  });
  if (cleaned !== loc.search) {
    st.retried = true;
    try { history.replaceState(history.state, '', loc.pathname + cleaned + loc.hash); } catch (e) { /* 老内核没有 */ }
  }

  w.addEventListener('error', function (e) {
    var t = e.target;
    if (t && t !== w && t.tagName) {
      var u = where(t.src || t.href);
      loaded[u] = '失败';
      note('加载失败 ' + t.tagName.toLowerCase() + ' ' + u);
      return;
    }
    var line = (e.message || '(无信息)');
    if (e.filename) line += ' @' + where(e.filename) + ':' + e.lineno + ':' + e.colno;
    if (e.error && e.error.stack) line += '\n' + e.error.stack;
    pushErr('error ' + line);
  }, true);
  // 元素的 load 事件不经过 window（DOM 规范的特例），只能挂在 document 上捕获
  d.addEventListener('load', function (e) {
    var t = e.target;
    if (t && t.tagName && (t.tagName === 'SCRIPT' || t.tagName === 'LINK')) {
      loaded[where(t.src || t.href)] = '成功';
    }
  }, true);
  w.addEventListener('unhandledrejection', function (e) {
    var r = e.reason;
    pushErr('rejection ' + (r && (r.stack || r.message) || String(r)));
  });
  d.addEventListener('DOMContentLoaded', function () {
    note('DOMContentLoaded');
    if (debug) showDebug();
  });
  w.addEventListener('load', function () {
    st.loadAt = now();
    note('load');
    // 入口脚本的 load 在它执行完（也就是挂载之后）才触发，诊断层这时再刷新一次
    // 按路由懒加载的页面脚本在这之后才下完，过一会儿再刷新一次
    setTimeout(refreshDebug, 0);
    setTimeout(refreshDebug, 1500);
  });
  w.addEventListener('pageshow', function (e) { if (e.persisted) note('从往返缓存恢复'); });
  d.addEventListener('visibilitychange', function () { note(d.hidden ? '切到后台' : '回到前台'); });

  function resources() {
    var out = [], i, el, u;
    var els = d.querySelectorAll('script[src], link[rel=stylesheet], link[rel=modulepreload]');
    for (i = 0; i < els.length; i++) {
      el = els[i];
      u = where(el.src || el.href);
      out.push('  ' + (loaded[u] || '未完成') + ' ' + el.tagName.toLowerCase() +
        (el.type ? '[' + el.type + ']' : '') + (el.rel ? '[' + el.rel + ']' : '') + ' ' + u);
    }
    return out;
  }

  function timing() {
    var out = [], i, en, p = w.performance;
    if (!p || !p.getEntriesByType) return out;
    var nav = p.getEntriesByType('navigation')[0];
    if (nav) {
      out.push('  首页 ' + nav.type + ' ' + Math.round(nav.duration) + 'ms ' +
        (nav.transferSize === 0 ? '本地缓存' : nav.transferSize + 'B') +
        (nav.responseStatus ? ' ' + nav.responseStatus : ''));
    }
    var res = p.getEntriesByType('resource');
    for (i = 0; i < res.length && out.length < 30; i++) {
      en = res[i];
      if (/^(img|image|xmlhttprequest|fetch|beacon)$/.test(en.initiatorType)) continue;
      out.push('  ' + where(en.name) + ' ' + Math.round(en.duration) + 'ms ' +
        (en.transferSize === 0 ? '本地缓存' : en.transferSize + 'B') +
        (en.responseStatus ? ' ' + en.responseStatus : ''));
    }
    return out;
  }

  function diag() {
    var nav = w.navigator || {};
    var conn = nav.connection || {};
    var app = d.getElementById('app');
    var s = d.createElement('script');
    var result = st.mounted ? '正常挂载，用时 ' + st.mountAt + 'ms' + (st.failed ? '（之前已判为失败：' + st.reason + '）' : '')
      : st.failed ? '失败：' + st.reason : '进行中';
    var lines = [
      '启动诊断 ' + new Date(t0).toISOString(),
      '结果：' + result,
      '地址：' + loc.host + shortPath(loc.pathname) + (st.retried ? '（重新加载后）' : ''),
      '来源：' + (where(d.referrer) || '无'),
      '浏览器：' + (nav.userAgent || ''),
      '支持 module 脚本：' + ('noModule' in s ? '是' : '否') +
        '；在线：' + (nav.onLine === false ? '否' : '是') +
        (conn.effectiveType ? '；网络：' + conn.effectiveType : '') +
        '；readyState：' + d.readyState +
        '；#app 子元素：' + (app ? app.childNodes.length : '无 #app'),
      '时间线：'
    ];
    lines = lines.concat(events.length ? events.map(function (x) { return '  ' + x; }) : ['  （无）']);
    lines.push('脚本与样式：');
    lines = lines.concat(resources());
    lines.push('资源计时：');
    lines = lines.concat(timing());
    lines.push('报错（' + errors.length + '）：');
    lines = lines.concat(errors.length ? errors.map(function (x) { return '  ' + x; }) : ['  （无）']);
    return lines.join('\n').slice(0, MAX_TEXT);
  }

  function send(message) {
    var body = JSON.stringify({
      kind: 'boot', type: 'BootFailure', message: message,
      route: shortPath(loc.pathname), diag: diag()
    });
    // sendBeacon 带不了自定义请求头，写接口缺 X-YVRUC 会被后端挡掉
    try {
      if (w.fetch) {
        w.fetch('/api/client-errors', {
          method: 'POST', keepalive: true, credentials: 'same-origin',
          headers: { 'Content-Type': 'application/json', 'X-YVRUC': '1' }, body: body
        })['catch'](function () {});
        return;
      }
    } catch (e) { /* 退到 XHR */ }
    try {
      var x = new XMLHttpRequest();
      x.open('POST', '/api/client-errors', true);
      x.setRequestHeader('Content-Type', 'application/json');
      x.setRequestHeader('X-YVRUC', '1');
      x.send(body);
    } catch (e) { /* 报不出去就算了 */ }
  }

  function el(tag, css, text) {
    var e = d.createElement(tag);
    if (css) e.style.cssText = css;
    if (text) e.appendChild(d.createTextNode(text));
    return e;
  }

  var BTN = 'display:inline-block;margin:8px;padding:8px 16px;border:0;border-radius:4px;' +
    'background:#409eff;color:#fff;font-size:14px;line-height:24px;cursor:pointer;';

  function reload() {
    var q = loc.search;
    loc.replace(loc.pathname + q + (q ? '&' : '?') + '_r=' + Date.now().toString(36) +
      Math.random().toString(36).slice(2, 6) + loc.hash);
  }

  function showFail() {
    if (failBox || !d.body) return;
    failBox = el('div', 'position:fixed;top:0;left:0;right:0;bottom:0;z-index:2147483000;' +
      'background:#fff;color:#303133;text-align:center;padding:24px;padding-top:30vh;' +
      'font:14px/1.6 -apple-system,BlinkMacSystemFont,"PingFang SC","Microsoft YaHei",sans-serif;');
    failBox.id = 'yvruc-boot-fail';
    failBox.appendChild(el('div', 'font-size:18px;margin-bottom:8px;',
      st.retried ? '页面还是没有打开' : '页面加载失败'));
    failBox.appendChild(el('div', 'color:#606266;margin-bottom:16px;', st.retried
      ? '请点右上角「…」选择「在浏览器打开」，或复制网址到手机自带的浏览器里打开。'
      : '可能是网络不稳定，或当前浏览器没能运行页面。'));
    var b = el('button', BTN, '点此重新加载');
    b.type = 'button';
    b.onclick = reload;
    failBox.appendChild(b);
    d.body.appendChild(failBox);
  }

  function refreshDebug() { if (debugText) debugText.value = diag(); }

  function showDebug() {
    if (debugBox || !d.body) return;
    debugBox = el('div', 'position:fixed;left:0;right:0;bottom:0;z-index:2147483600;' +
      'background:rgba(0,0,0,.88);color:#fff;padding:8px;font-size:12px;');
    debugBox.id = 'yvruc-boot-debug';
    debugText = el('textarea', 'display:block;box-sizing:border-box;width:100%;height:40vh;' +
      'background:transparent;color:#fff;border:1px solid #666;font:12px/1.5 monospace;padding:4px;');
    debugText.readOnly = true;
    debugText.setAttribute('aria-label', '启动诊断');
    var copy = el('button', BTN, '复制');
    copy.type = 'button';
    copy.onclick = function () {
      refreshDebug();
      debugText.focus();
      debugText.select();
      var ok = false;
      try { ok = d.execCommand('copy'); } catch (e) { ok = false; }
      copy.textContent = ok ? '已复制' : '请长按文字手动复制';
    };
    var again = el('button', BTN, '刷新内容');
    again.type = 'button';
    again.onclick = refreshDebug;
    var close = el('button', BTN, '关闭');
    close.type = 'button';
    close.onclick = function () { debugBox.parentNode.removeChild(debugBox); debugBox = debugText = null; };
    debugBox.appendChild(debugText);
    debugBox.appendChild(copy);
    debugBox.appendChild(again);
    debugBox.appendChild(close);
    d.body.appendChild(debugBox);
    refreshDebug();
  }

  function fail(reason) {
    st.failed = true;
    st.reason = reason;
    note('判为失败：' + reason);
    showFail();
    send('页面启动失败：' + reason);
    refreshDebug();
  }

  function tick() {
    if (st.mounted || st.failed) {
      clearInterval(timer);
      return;
    }
    var t = now();
    if (st.loadAt && t - st.loadAt >= AFTER_LOAD) fail('页面加载完 ' + Math.round(AFTER_LOAD / 1000) + ' 秒后主程序仍未挂载');
    else if (t >= HARD) fail('打开 ' + Math.round(HARD / 1000) + ' 秒后页面仍未加载完');
    else refreshDebug();
  }
  timer = setInterval(tick, 500);

  w.__yvrucBoot = {
    mounted: function () {
      if (st.mounted) return;
      st.mounted = true;
      st.mountAt = now();
      note('主程序已挂载');
      clearInterval(timer);
      if (failBox) {
        failBox.parentNode.removeChild(failBox);
        failBox = null;
        // 判了失败之后又起来了：多半是网络慢。报一条，好知道兜底判得是不是太早
        send('页面启动慢：' + Math.round(st.mountAt / 1000) + ' 秒后才挂载');
      }
      refreshDebug();
    }
  };
})();

"""极简 CDP 客户端。

为什么不用 Selenium / Playwright：
雨云签到的人机验证（Cap）会在 instrumentation 里检测自动化特征，
chromedriver 注入的 ``cdc_`` 变量、Playwright 的 ``--enable-automation`` 启动参数
都会被判定为 automated_browser，验证直接 blocked。
这里改为自行启动一个普通 Chrome，再通过 DevTools 协议（CDP）操作页面，
浏览器侧看不到 webdriver / cdc_ 等痕迹，配合真实鼠标轨迹即可通过校验。

依赖：websocket-client
"""

import json
import os
import random
import shutil
import socket
import subprocess
import tempfile
import time
import urllib.parse
import urllib.request

from websocket import create_connection

CHROME_CANDIDATES = [
    os.environ.get('CHROME_PATH', ''),
    r'C:\Program Files\Google\Chrome\Application\chrome.exe',
    r'C:\Program Files (x86)\Google\Chrome\Application\chrome.exe',
    os.path.expandvars(r'%LOCALAPPDATA%\Google\Chrome\Application\chrome.exe'),
    '/usr/bin/google-chrome',
    '/usr/bin/google-chrome-stable',
    '/usr/bin/chromium',
    '/usr/bin/chromium-browser',
    '/snap/bin/chromium',
]


def find_chrome():
    for path in CHROME_CANDIDATES:
        if path and os.path.exists(path):
            return path
    for name in ('google-chrome', 'google-chrome-stable', 'chromium', 'chromium-browser', 'chrome'):
        found = shutil.which(name)
        if found:
            return found
    raise RuntimeError('未找到 Chrome/Chromium，请安装或通过 CHROME_PATH 指定可执行文件路径')


def _free_port():
    sock = socket.socket()
    sock.bind(('127.0.0.1', 0))
    port = sock.getsockname()[1]
    sock.close()
    return port


class Chrome:
    """以调试端口启动的真实 Chrome 实例。"""

    def __init__(self, headless=False, user_data_dir=None, extra_args=None):
        self.port = _free_port()
        self.profile = user_data_dir or tempfile.mkdtemp(prefix='rainyun-profile-')
        args = [
            find_chrome(),
            f'--remote-debugging-port={self.port}',
            f'--user-data-dir={self.profile}',
            '--no-first-run',
            '--no-default-browser-check',
            '--no-sandbox',
            '--disable-dev-shm-usage',
            '--lang=zh-CN',
            '--accept-lang=zh-CN,zh',
            '--window-size=1260,900',
            # Cap 的 instrumentation 跑在隐藏 iframe 里，后台节流会让它超时
            '--disable-background-timer-throttling',
            '--disable-backgrounding-occluded-windows',
            '--disable-renderer-backgrounding',
            '--disable-features=CalculateNativeWinOcclusion',
        ]
        if headless:
            # 无头模式下 Cap 的人机验证基本无法通过，仅作为兜底
            args.append('--headless=new')
        if extra_args:
            args.extend(extra_args)
        args.append('about:blank')
        self._log = open(os.path.join(self.profile, 'chrome.log'), 'wb')
        self.proc = subprocess.Popen(args, stdout=self._log, stderr=subprocess.STDOUT)
        self._wait_ready()

    def _wait_ready(self, timeout=40):
        end = time.time() + timeout
        while time.time() < end:
            if self.proc.poll() is not None:
                raise RuntimeError('Chrome 进程提前退出，请检查 CHROME_PATH 与依赖库')
            try:
                info = json.load(urllib.request.urlopen(
                    f'http://127.0.0.1:{self.port}/json/version', timeout=1))
                self.ws_url = info['webSocketDebuggerUrl']
                return
            except Exception:
                time.sleep(0.3)
        raise RuntimeError('Chrome 调试端口未就绪')

    def new_tab(self, url='about:blank'):
        req = urllib.request.Request(
            f'http://127.0.0.1:{self.port}/json/new?{urllib.parse.quote(url, safe=":/?=&")}',
            method='PUT')
        info = json.load(urllib.request.urlopen(req, timeout=10))
        return Tab(info['webSocketDebuggerUrl'])

    def close(self):
        for action in (self.proc.terminate, self.proc.kill):
            try:
                action()
                self.proc.wait(timeout=10)
                break
            except Exception:
                continue
        try:
            self._log.close()
        except Exception:
            pass
        shutil.rmtree(self.profile, ignore_errors=True)


class Tab:
    """一个标签页的 CDP 会话。"""

    def __init__(self, ws_url):
        self.ws = create_connection(ws_url, timeout=60, max_size=None)
        self._mid = 0
        self.events = []
        self.call('Page.enable')
        self.call('Runtime.enable')

    # ---- 基础调用 ----
    def call(self, method, **params):
        self._mid += 1
        mid = self._mid
        self.ws.send(json.dumps({'id': mid, 'method': method, 'params': params}))
        while True:
            msg = json.loads(self.ws.recv())
            if msg.get('id') == mid:
                if 'error' in msg:
                    raise RuntimeError(f'{method} 调用失败: {msg["error"]}')
                return msg.get('result', {})
            if 'method' in msg:
                self.events.append(msg)
                if len(self.events) > 500:
                    del self.events[:200]

    def pump(self, seconds=0.2):
        """读取一段时间内的事件，返回新增事件。"""
        start = len(self.events)
        end = time.time() + seconds
        while time.time() < end:
            try:
                self.ws.settimeout(max(0.01, end - time.time()))
                msg = json.loads(self.ws.recv())
            except Exception:
                break
            if 'method' in msg:
                self.events.append(msg)
        return self.events[start:]

    # ---- 页面操作 ----
    def goto(self, url, wait=3.0):
        self.call('Page.navigate', url=url)
        time.sleep(wait)

    def eval(self, expression, await_promise=False):
        res = self.call('Runtime.evaluate', expression=expression, returnByValue=True,
                        awaitPromise=await_promise, userGesture=True)
        if res.get('exceptionDetails'):
            detail = res['exceptionDetails']
            raise RuntimeError(detail.get('exception', {}).get('description') or detail.get('text') or 'JS 执行异常')
        return res.get('result', {}).get('value')

    def wait_for(self, expression, timeout=30, interval=0.4):
        """轮询 JS 表达式直到返回真值。"""
        end = time.time() + timeout
        while time.time() < end:
            try:
                value = self.eval(expression)
            except Exception:
                value = None
            if value:
                return value
            time.sleep(interval)
        return None

    def set_input(self, selector, value):
        """用原生 setter 赋值并派发 input/change，避免 Vue 双向绑定失效。"""
        script = (
            '(function(sel, val){var el=document.querySelector(sel);'
            'if(!el) return false;'
            "var d=Object.getOwnPropertyDescriptor(window.HTMLInputElement.prototype,'value');"
            'd.set.call(el, val);'
            "el.dispatchEvent(new Event('input',{bubbles:true}));"
            "el.dispatchEvent(new Event('change',{bubbles:true}));"
            'return el.value === val;})'
        )
        return self.eval(f'({script})({json.dumps(selector)}, {json.dumps(value)})')

    def fetch_json(self, url, method='GET', body=None):
        """在页面上下文里发请求，自动带上 Cookie / CSRF 头。"""
        headers = {}
        if body is not None:
            headers['Content-Type'] = 'application/json'
        opts = {'method': method, 'credentials': 'include', 'headers': headers}
        if body is not None:
            opts['body'] = json.dumps(body)
        expr = (
            '(async function(){'
            f'var r = await fetch({json.dumps(url)}, {json.dumps(opts)});'
            'var t = await r.text();'
            'try { return {status: r.status, json: JSON.parse(t)}; }'
            'catch (e) { return {status: r.status, text: t}; }'
            '})()'
        )
        return self.eval(expr, await_promise=True)

    # ---- 鼠标 ----
    def mouse(self, x, y, kind='mouseMoved', button='none', clicks=0):
        self.call('Input.dispatchMouseEvent', type=kind, x=x, y=y, button=button,
                  clickCount=clicks, buttons=1 if kind == 'mousePressed' else 0)

    def human_click(self, x, y, seed=None):
        """带缓动曲线、抖动与按压时长的鼠标点击。

        Cap 会统计真实鼠标轨迹（pointermove 的 isTrusted、位移、时间间隔），
        瞬间跳跃的点击会被判为脚本操作。
        """
        rnd = random.Random(seed if seed is not None else int(time.time() * 1000))
        start_x = x - rnd.randint(180, 320)
        start_y = y - rnd.randint(90, 200)
        steps = rnd.randint(55, 75)
        for i in range(1, steps + 1):
            p = i / steps
            ease = p * p * (3 - 2 * p)
            self.mouse(start_x + (x - 18 - start_x) * ease + rnd.uniform(-2.5, 2.5),
                       start_y + (y - 7 - start_y) * ease + rnd.uniform(-2.5, 2.5))
            time.sleep(rnd.randint(8, 26) / 1000)
        time.sleep(rnd.randint(120, 220) / 1000)
        for i in range(1, 13):
            p = i / 12
            self.mouse(x - 18 + 18 * p + rnd.uniform(-1.5, 1.5),
                       y - 7 + 7 * p + rnd.uniform(-1.5, 1.5))
            time.sleep(rnd.randint(8, 20) / 1000)
        time.sleep(rnd.randint(90, 160) / 1000)
        self.mouse(x, y, 'mousePressed', 'left', 1)
        time.sleep(rnd.randint(70, 120) / 1000)
        self.mouse(x, y, 'mouseReleased', 'left', 1)

    def click_element(self, selector, index=0):
        """计算元素中心坐标后用人类轨迹点击。"""
        box = self.eval(
            '(function(sel, idx){var els=document.querySelectorAll(sel);var el=els[idx];'
            'if(!el) return null;'
            'var r=el.getBoundingClientRect();'
            'if(!r.width || !r.height) return null;'
            'return {x:r.x+r.width/2, y:r.y+r.height/2};})'
            f'({json.dumps(selector)}, {index})'
        )
        if not box:
            return False
        self.human_click(box['x'], box['y'])
        return True

    def screenshot(self, path):
        try:
            data = self.call('Page.captureScreenshot', format='png')
            import base64
            with open(path, 'wb') as fh:
                fh.write(base64.b64decode(data['data']))
        except Exception:
            pass

    def close(self):
        try:
            self.ws.close()
        except Exception:
            pass

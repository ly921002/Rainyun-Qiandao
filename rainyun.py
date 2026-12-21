"""雨云自动签到（2026-12 新版 Cap 人机验证流程）。

雨云在 2026-12 前后重做了签到：
  * 签到入口从「领取奖励」链接改成 ``button.daily-check-in-task`` 独立按钮，
    点击后弹出签到弹窗，需要在弹窗里二选一（500 积分 / 抽奖券）。
  * 提交接口变成 ``POST /user/reward/tasks``，body 为
    ``{"task_name": "每日签到", "reward": "point", "cap_token": "..."}``；
    缺 cap_token 时返回 ``400 / code=10004 验证码校验失败``。
  * cap_token 由 cap.rainyun.cn（sitekey ``d70bd4ba88``）签发，需要解
    4 个 hashwx PoW 并附带 instrumentation 行为指纹（鼠标轨迹、环境检测）。

因此旧版「ddddocr 识别腾讯 tcaptcha 拼图」的代码已完全失效，本文件重写为：
用真实 Chrome + CDP 驱动页面，让页面自己的前端逻辑去完成 PoW 与提交，
脚本只负责用人类鼠标轨迹点掉 Cap 的验证按钮。

环境变量：
  RAINYUN_USER / RAINYUN_PASS  账号密码，多账号用换行分隔且数量一致
  REWARD                      point（500 积分，默认）| ticket（抽奖券）
  HEADLESS                    true 时无头运行（Cap 极可能失败，仅兜底）
  DEBUG                       true 时保留浏览器窗口并打印更多日志
  MAX_RETRIES                 单个账号失败重试次数，默认 2
  CHECKIN_ACCOUNT_INDEX       只跑第 N 个账号（1 起，0 表示全部）
  CAP_CLICK_RETRIES           Cap 验证按钮最多重点几次，默认 4
  CHECKIN_TIMEOUT             Cap 验证等待秒数，默认 120
  NOTIFY_ENABLED / NOTIFY_ONLY_FAILURE  通知开关
"""

import json
import logging
import os
import random
import sys
import time
from datetime import datetime, timedelta, timezone

from cdp_client import Chrome

try:
    from dotenv import load_dotenv
    load_dotenv()
except Exception:
    pass

try:
    from notify import send as notify_send
except Exception:  # pragma: no cover
    notify_send = None

logger = logging.getLogger(__name__)

API = 'https://api.v2.rainyun.com'
LOGIN_URL = 'https://app.rainyun.com/auth/login'
EARN_URL = 'https://app.rainyun.com/account/reward/earn'

# 页面结构常量（与 3545.*.js 里的 DailyCheckIn 组件保持一致）
TASK_BTN = 'button.daily-check-in-task'
REWARD_BTN = 'button.daily-check-in__reward'
MODAL_TITLE = '.daily-check-in__title'
MODAL_STATUS = '.daily-check-in__status'
TOAST_SEL = '.el-message, .toast, [role=alert], .Vue-Toastification__toast'

REWARD_TYPES = {'point': 0, 'ticket': 1}


def _env_int(name, default, minimum=0):
    try:
        value = int(os.environ.get(name, '') or default)
    except (TypeError, ValueError):
        return default
    return max(minimum, value)


def mask_account(name):
    if not name:
        return '***'
    if len(name) <= 4:
        return name[0] + '***'
    if len(name) <= 8:
        return name[:2] + '***' + name[-1]
    return name[:3] + '***' + name[-4:]


def beijing_now():
    return datetime.now(timezone.utc) + timedelta(hours=8)


# ---------------------------------------------------------------- 页面读取工具

def read_tasks(tab):
    """通过页面上下文读任务列表（自动带 Cookie / CSRF）。"""
    result = tab.fetch_json(f'{API}/user/reward/tasks')
    if not isinstance(result, dict):
        return None, '接口返回异常'
    if result.get('status') != 200:
        return None, f"HTTP {result.get('status')} {str(result.get('json') or result.get('text'))[:80]}"
    payload = result.get('json') or {}
    if payload.get('code') != 200:
        return None, f"code={payload.get('code')} {payload.get('message', '')}"
    return payload.get('data') or [], ''


def find_checkin_task(tasks):
    for task in tasks or []:
        if task.get('Name') == '每日签到':
            return task
    return None


def read_points(tab):
    result = tab.fetch_json(f'{API}/user/?no_cache=true')
    try:
        data = (result.get('json') or {}).get('data') or {}
        total = int(data.get('Points') or 0) + int(data.get('PointsFromProduct') or 0)
        return total
    except Exception:
        return None


def read_toasts(tab):
    try:
        return [t for t in (tab.eval(
            f'[...document.querySelectorAll({json.dumps(TOAST_SEL)})]'
            '.map(function(e){return (e.innerText||"").trim()}).filter(Boolean)') or []) if t]
    except Exception:
        return []


def read_modal_state(tab):
    """返回弹窗标题、副标题与 cap-widget 状态。"""
    script = '''(function(){
        var t = document.querySelector(%s);
        var s = document.querySelector(%s);
        var w = document.querySelector('cap-widget');
        var box = null, label = '', state = null;
        if (w && w.getClientRects().length) {
            var r = w.getBoundingClientRect();
            box = {x: r.x + r.width / 2, y: r.y + r.height / 2, w: r.width, h: r.height};
            var root = w.shadowRoot;
            if (root) {
                var cap = root.querySelector('.captcha');
                state = cap ? cap.getAttribute('data-state') : null;
                var lab = root.querySelector('.label.active');
                label = lab ? (lab.textContent || '').trim() : '';
            }
        }
        return {title: t ? (t.textContent || '').trim() : '',
                status: s ? (s.textContent || '').trim() : '',
                token: (w && w.token) ? String(w.token) : null,
                cap: box, capState: state, capLabel: label,
                task: (document.querySelector('%s') || {}).innerText || ''};
    })()''' % (json.dumps(MODAL_TITLE), json.dumps(MODAL_STATUS), TASK_BTN)
    try:
        return tab.eval(script) or {}
    except Exception:
        return {}


# ---------------------------------------------------------------- 登录

CAP_VISIBLE = ("(function(){var w=document.querySelector('cap-widget');"
               "return !!(w && w.getClientRects().length);})()")


def solve_cap(tab, label='人机验证', retries=4, wait_seconds=90, stop_when=None):
    """点击页面上的 Cap 人机验证按钮，直到拿到 token 或判定失败。

    页面拿到 token 后会自己重发业务请求（登录 / 签到），这里只负责把验证做掉。
    ``stop_when`` 是 JS 表达式，为真时提前结束（例如已跳转到面板）。
    """
    for attempt in range(1, retries + 1):
        state = read_modal_state(tab)
        if state.get('token'):
            return state['token']
        cap = state.get('cap')
        if not cap:
            if not tab.wait_for(CAP_VISIBLE, timeout=8):
                return None
            continue

        logger.info(f'{label}：第 {attempt}/{retries} 次点击验证按钮'
                    f'（{state.get("capLabel") or "点击验证"}）')
        tab.human_click(cap['x'], cap['y'])

        deadline = time.time() + wait_seconds
        while time.time() < deadline:
            time.sleep(2)
            if stop_when and tab.eval(stop_when):
                return None
            state = read_modal_state(tab)
            if state.get('token'):
                logger.info(f'{label}：验证通过，cap_token 长度 {len(state["token"])}')
                return state['token']
            toasts = read_toasts(tab)
            if state.get('capState') == 'error' or any('人机验证失败' in t for t in toasts):
                logger.warning(f'{label}：验证失败，准备重试')
                break
            if not state.get('cap'):
                return None
        time.sleep(random.uniform(1.0, 2.0))
    return None


def login(tab, user, pwd, cap_retries=4, cap_timeout=90):
    tab.goto(LOGIN_URL, wait=4)
    if not tab.wait_for('!!document.querySelector(\'input[name="login-field"]\')', timeout=40):
        raise RuntimeError('登录页未加载完成')

    if not tab.set_input('input[name="login-field"]', user):
        raise RuntimeError('用户名输入失败')
    if not tab.set_input('input[name="login-password"]', pwd):
        raise RuntimeError('密码输入失败')
    time.sleep(random.uniform(0.3, 0.7))
    tab.eval('document.querySelector(\'button[type="submit"]\').click()')

    on_dashboard = "location.href.indexOf('/dashboard') >= 0"
    deadline = time.time() + 45
    solved = False
    while time.time() < deadline:
        time.sleep(1.5)
        if tab.eval(on_dashboard):
            return True

        # 登录接口返回 10004 后，前端会弹出 Cap 人机验证
        if tab.eval(CAP_VISIBLE):
            if solved:
                continue
            logger.info('登录需要人机验证，开始处理')
            solve_cap(tab, label='登录验证', retries=cap_retries,
                      wait_seconds=cap_timeout, stop_when=on_dashboard)
            solved = True
            continue

        toasts = read_toasts(tab)
        for toast in toasts:
            if '密码错误' in toast or '用户名或密码' in toast:
                raise RuntimeError('用户名或密码错误')
            if '验证' in toast and '失败' in toast and '人机' not in toast:
                raise RuntimeError(f'登录被拦截: {toast}')
    raise RuntimeError('登录超时，未跳转到面板')


# ---------------------------------------------------------------- 签到

def claim_checkin(tab, reward='point', cap_retries=4, cap_timeout=120):
    """执行一次签到，返回 (success, already_done, message, points)。"""
    tab.goto(EARN_URL, wait=5)
    if not tab.wait_for(f'!!document.querySelector("{TASK_BTN}")', timeout=40):
        raise RuntimeError('赚取积分页未渲染出签到按钮')

    tasks, err = read_tasks(tab)
    if err:
        raise RuntimeError(f'读取任务失败: {err}')
    task = find_checkin_task(tasks)
    if not task:
        raise RuntimeError('任务列表里没有「每日签到」')
    status = task.get('Status')
    if status == 2:
        return True, True, '今日已签到', read_points(tab)
    if status != 1:
        return False, False, f'签到不可用（Status={status}）', read_points(tab)

    points_before = read_points(tab)
    logger.info(f'签到前积分: {points_before}')

    # 打开签到弹窗
    if not tab.click_element(TASK_BTN):
        raise RuntimeError('点击签到入口失败')
    if not tab.wait_for(f'document.querySelectorAll("{REWARD_BTN}").length > 0', timeout=20):
        raise RuntimeError('签到弹窗未出现奖励选项')
    time.sleep(random.uniform(0.6, 1.2))

    index = REWARD_TYPES.get(reward, 0)
    labels = tab.eval(f'[...document.querySelectorAll("{REWARD_BTN}")]'
                      '.map(function(e){return (e.innerText||"").replace(/\\s+/g," ").trim()})')
    logger.info(f'可选奖励: {labels}')
    if len(labels or []) <= index:
        raise RuntimeError(f'没有第 {index + 1} 个奖励选项')
    if not tab.click_element(REWARD_BTN, index):
        raise RuntimeError('点击奖励选项失败')
    logger.info(f'已选择奖励: {labels[index]}')

    done_expr = ("(function(){var t=document.querySelector('.daily-check-in__title');"
                 "return !!(t && /已签到|已领取/.test(t.textContent||''));})()")
    token = solve_cap(tab, label='签到验证', retries=cap_retries,
                      wait_seconds=cap_timeout, stop_when=done_expr)

    # 等页面把签到结果落定
    deadline = time.time() + 90
    while time.time() < deadline:
        time.sleep(2)
        state = read_modal_state(tab)
        toasts = read_toasts(tab)
        if any('已经领取过' in t for t in toasts):
            return True, True, '今日已签到（服务端提示已领取）', read_points(tab)
        if state.get('title') and ('已签到' in state['title'] or '已领取' in state['title']):
            points_after = read_points(tab)
            logger.info(f'签到成功，积分: {points_before} -> {points_after}')
            return True, False, '签到成功', points_after
        if '已完成' in (state.get('task') or ''):
            points_after = read_points(tab)
            return True, False, '签到成功', points_after
        if any('签到成功' in t for t in toasts):
            points_after = read_points(tab)
            return True, False, '签到成功', points_after

    # 兜底：用接口二次确认（也覆盖「页面卡在验证但仍成功」的情况）
    tasks, err = read_tasks(tab)
    task = find_checkin_task(tasks)
    if task and task.get('Status') == 2:
        return True, False, '签到成功（接口确认）', read_points(tab)

    if token:
        # 页面没自动重提交时，直接带 cap_token 打接口
        result = tab.fetch_json(f'{API}/user/reward/tasks', method='POST',
                                body={'task_name': '每日签到', 'reward': reward, 'cap_token': token})
        payload = result.get('json') or {}
        code = payload.get('code')
        if code == 200:
            return True, False, '签到成功（接口提交）', read_points(tab)
        if code == 30107:
            return True, True, '今日已签到（服务端提示已领取）', read_points(tab)
        return False, False, f"提交失败 code={code} {payload.get('message', '')}", read_points(tab)

    return False, False, '未能确认签到结果', read_points(tab)


# ---------------------------------------------------------------- 单账号

def sign_in_account(user, pwd, reward='point', headless=False, debug=False,
                    cap_retries=4, cap_timeout=120):
    chrome = None
    tab = None
    masked = mask_account(user)
    started = time.time()
    shot_dir = os.path.dirname(os.path.abspath(__file__))

    def shot(tag):
        """失败时也留一张截图，便于在 CI 里排查。"""
        if not tab:
            return
        name = f'debug_{masked.replace("*", "x")}_{tag}.png'
        try:
            tab.screenshot(os.path.join(shot_dir, name))
            logger.info(f'[{masked}] 截图已保存: {name}')
        except Exception:
            pass

    try:
        logger.info(f'[{masked}] 启动浏览器')
        chrome = Chrome(headless=headless and not debug)
        tab = chrome.new_tab()

        logger.info(f'[{masked}] 登录')
        login(tab, user, pwd, cap_retries=cap_retries, cap_timeout=cap_timeout)

        logger.info(f'[{masked}] 进入签到页')
        success, already, message, points = claim_checkin(
            tab, reward=reward, cap_retries=cap_retries, cap_timeout=cap_timeout)

        cost = time.time() - started
        logger.info(f'[{masked}] {message}，积分 {points}，耗时 {cost:.1f}s')
        if debug:
            shot('ok')
        return {
            'username': masked,
            'status': success,
            'already_done': already,
            'message': message,
            'points': points,
        }
    except Exception as exc:
        logger.error(f'[{masked}] 执行失败: {exc}')
        shot('err')
        return {'username': masked, 'status': False, 'already_done': False,
                'message': str(exc)[:160], 'points': None}
    finally:
        if tab:
            tab.close()
        if chrome:
            chrome.close()


# ---------------------------------------------------------------- 入口

def parse_accounts():
    users = [u.strip() for u in (os.environ.get('RAINYUN_USER', '') or '').replace('\r', '').split('\n') if u.strip()]
    pwds = [p.strip() for p in (os.environ.get('RAINYUN_PASS', '') or '').replace('\r', '').split('\n') if p.strip()]
    if not users or not pwds:
        raise ValueError('未配置 RAINYUN_USER / RAINYUN_PASS')
    if len(users) != len(pwds):
        raise ValueError(f'账号数({len(users)})与密码数({len(pwds)})不一致')
    return list(zip(users, pwds))


def run_all():
    accounts = parse_accounts()
    only = _env_int('CHECKIN_ACCOUNT_INDEX', 0)
    if only:
        if only > len(accounts):
            raise ValueError(f'CHECKIN_ACCOUNT_INDEX={only} 超出账号数 {len(accounts)}')
        accounts = [accounts[only - 1]]
        logger.info(f'单账号模式：只执行第 {only} 个账号')

    reward = (os.environ.get('REWARD', 'point') or 'point').strip().lower()
    if reward not in REWARD_TYPES:
        logger.warning(f'REWARD={reward} 无效，回退 point')
        reward = 'point'
    headless = (os.environ.get('HEADLESS', 'false') or '').strip().lower() in ('1', 'true', 'yes')
    debug = (os.environ.get('DEBUG', 'false') or '').strip().lower() in ('1', 'true', 'yes')
    retries = _env_int('MAX_RETRIES', 2)
    cap_retries = _env_int('CAP_CLICK_RETRIES', 4, minimum=1)
    cap_timeout = _env_int('CHECKIN_TIMEOUT', 120, minimum=30)

    logger.info(f'共 {len(accounts)} 个账号，奖励类型 {reward}，重试上限 {retries}')

    results = []
    for idx, (user, pwd) in enumerate(accounts, 1):
        logger.info(f'===== 账号 {idx}/{len(accounts)} =====')
        attempt = 0
        result = None
        while attempt <= retries:
            if attempt:
                wait = random.randint(20, 40)
                logger.info(f'第 {attempt} 次重试，等待 {wait}s')
                time.sleep(wait)
            result = sign_in_account(user, pwd, reward=reward, headless=headless, debug=debug,
                                     cap_retries=cap_retries, cap_timeout=cap_timeout)
            if result['status']:
                break
            attempt += 1
        results.append(result)

    ok = sum(1 for r in results if r['status'])
    logger.info(f'完成：{ok}/{len(results)} 成功')
    return results


NOTIFY_KEYS = (
    'PUSH_PLUS_TOKEN', 'PUSH_PLUS_USER', 'SMTP_SERVER', 'SMTP_EMAIL', 'SMTP_PASSWORD',
    'BARK_PUSH', 'DD_BOT_TOKEN', 'DD_BOT_SECRET', 'FSKEY', 'TG_BOT_TOKEN', 'TG_USER_ID',
    'PUSH_KEY', 'GOBOT_URL', 'GOTIFY_URL', 'IGOT_URL', 'QMSG_KEY', 'QQ_SKEY', 'QQ_MODE',
    'WEBHOOK_URL', 'PUSHDEER_URL', 'CHRONOCAT_URL', 'WEBHOOK_METHOD', 'NTFY_TOPIC',
    'SYNOLOGY_URL', 'GITHUB_PROXY',
)


def has_notify_channel():
    return any((os.environ.get(key) or '').strip() for key in NOTIFY_KEYS)


def send_notification(results):
    if notify_send is None:
        logger.warning('未加载 notify.py，跳过通知')
        return False
    if not has_notify_channel():
        logger.warning('未配置任何推送渠道，跳过通知（可用 PUSH_PLUS_TOKEN / SMTP_* / TG_BOT_TOKEN 等）')
        return False
    total = len(results)
    ok = sum(1 for r in results if r['status'])
    fresh = sum(1 for r in results if r['status'] and not r['already_done'])
    if ok == total:
        mark = '✅'
    elif ok == 0:
        mark = '❌'
    else:
        mark = '⚠️'
    title = f'{mark} 雨云签到 {ok}/{total} 成功'
    lines = [
        f"运行时间: {beijing_now().strftime('%Y-%m-%d %H:%M')}",
        f'成功 {ok} | 失败 {total - ok} | 今日新领取 {fresh}',
        '',
    ]
    for i, r in enumerate(results, 1):
        if r['status']:
            tag = '（今日已签到）' if r['already_done'] else ''
            lines.append(f"{i}. {r['username']}: ✅ {r['message']}{tag} 积分 {r['points']}")
        else:
            lines.append(f"{i}. {r['username']}: ❌ {r['message']}")
    if os.environ.get('GITHUB_RUN_URL'):
        lines.append('')
        lines.append(f"日志: {os.environ['GITHUB_RUN_URL']}")
    try:
        notify_send(title, '\n'.join(lines))
        return True
    except Exception as exc:
        logger.error(f'发送通知失败: {exc}')
        return False


def main():
    logging.basicConfig(level=logging.INFO,
                        format='%(asctime)s - %(levelname)s - %(message)s')
    version = '3.0 (Cap PoW)'
    logger.info('-' * 62)
    logger.info(f'雨云自动签到 v{version}')
    logger.info('-' * 62)

    try:
        results = run_all()
    except Exception as exc:
        logger.error(f'任务启动失败: {exc}')
        sys.exit(1)

    notify_enabled = (os.environ.get('NOTIFY_ENABLED', 'true') or '').strip().lower() != 'false'
    only_fail = (os.environ.get('NOTIFY_ONLY_FAILURE', 'false') or '').strip().lower() == 'true'
    failed = [r for r in results if not r['status']]
    if notify_enabled and not (only_fail and not failed):
        send_notification(results)

    if len(failed) == len(results):
        logger.error('所有账号签到失败')
        sys.exit(1)


if __name__ == '__main__':
    main()

# -*- coding: utf-8 -*-
"""TeleAgent 云电脑保活脚本（Playwright 异步版）

流程（与 Selenium 版 teleagent_alive.py 完全一致）：
1. 打开 TeleAgent 首页，若本地存在 teleagent.cookie 则加载；
2. 未登录时使用 config.json 中的账号密码登录（含滑块验证码自动识别），成功后保存 cookie；
3. 登录后检查 aria-label 含“云电脑状态：”的元素，文本为“运行中”时执行定时任务；
4. 定时任务：从 input_text 数组中随机取一条，向 role="textbox" 输入并回车，等待响应，成功文本包含“查询正常完成 / 退出码 0”，
   失败则刷新页面重试；
5. cron 为任务列表，每项含 id、cron（周期秒数），id 对应 TASK_HANDLERS 中的处理函数：
   chat（向对话框发送随机指令）、daily_signin（新标签页每日签到）；
6. 每隔 status_interval 秒检查一次云电脑状态：运行中正常；连接中累计等待次数；连续两次连接中或其它文本视为异常，刷新页面。

浏览器使用 Playwright（async_api）驱动本机已安装的 Microsoft Edge（channel="msedge"），无需下载驱动或浏览器内核；
config.json 中的 driver_path 仅保留兼容校验，Playwright 版不使用。
"""

import asyncio
import base64
import json
import os
import random
import re
import sys
import time
import traceback

import cv2
import numpy as np
from playwright.async_api import async_playwright

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.path.join(BASE_DIR, "config.json")
COOKIE_PATH = os.path.join(BASE_DIR, "teleagent.cookie")

COMPUTER_SELECTOR = "button[data-slot='dialog-trigger']"
COMPUTER_CONFIG = {
    "title":"专属云电脑",
    "panel_close_selector":"button:has(svg.lucide-panel-right-close)",
    "dialog_selector":"div[role='dialog']",
    "input_selector":'div[role="dialog"] label:has(input[value="pro"])',
    "confirm_selector":"div[role='dialog'] div[data-slot='dialog-footer'] button[data-slot='button']",
    "unpin_selector":"button[aria-label='取消固定预览']",
    "switch_timeout": 15,      # 切换后等待电脑类型文本变化的秒数
    }
    
STATUS_SELECTOR = "[aria-label*='云端环境状态']"

# 配置缺省值：config.json 未提供或为空时使用
DEFAULT_CONFIG = {
    "homepage": "https://agent.teleai.com.cn/teleagent",
    "user": "",
    "password": "",
    "cron": [],                   # 任务列表：每项含 id、cron（周期秒数）、input_text（指令数组）
    "headless": False,
    "driver_path": "",
    "wait_timeout": 60,           # 单次定时任务等待回复的最长秒数
    "status_interval": 60,        # 云电脑状态检查间隔（秒）
    "status_running": "运行中",
    "status_connecting": "连接中",
    "mask_button_text": "开始体验",  # 登录后遮罩上的按钮文本
    "mask_timeout": 15,           # 等待遮罩按钮出现的秒数（遮罩为懒加载）
    "mask_wait": 2,               # 点击遮罩按钮后的等待秒数
    "signin_score_text": "每日登录积分",  # 签到任务：定位积分区域的文本
    "signin_claimed_text": "今日已领",    # 签到任务：已领取标记
    "signin_claim_text": "领取",          # 签到任务：领取控件文本关键字
    "signin_timeout": 30,         # 签到任务：等待积分区域出现的秒数
    "cron_retry": 3,              # 单轮定时任务最多尝试次数
    "login_retry": 3,             # 登录提交（含验证码）最多尝试次数
    "login_timeout": 40,          # 登录后等待页面跳转的最长秒数
    "ready_check_timeout": 20,    # 刷新后快速检查页面是否就绪的秒数
    "app_ready_timeout": 90,      # 首次打开页面等待应用加载的秒数
    "page_wait": 5,               # 打开/刷新页面后的基础等待秒数
    "context_wait": 15,           # 出现“任务上下文”后至少等待的秒数
    "exit_code_keyword": "退出码",
    "success_texts": ["查询正常完成"],
    "fail_texts": ["执行失败", "请求失败", "调用失败", "命令执行失败"],
    "done_texts": ["已完成本轮思考与执行"],
    "context_text": "任务上下文",
    "restart_delay": 10,          # 浏览器异常退出后重启等待秒数
}

_POSITIVE_INT_KEYS = (
    "wait_timeout", "status_interval", "cron_retry", "login_retry",
    "login_timeout", "ready_check_timeout", "app_ready_timeout", "page_wait", "restart_delay",
    "signin_timeout",
)
_NON_NEGATIVE_INT_KEYS = ("mask_timeout", "mask_wait", "context_wait")
_TEXT_KEYS = (
    "status_running", "status_connecting", "mask_button_text", "exit_code_keyword", "context_text",
    "signin_score_text", "signin_claimed_text", "signin_claim_text",
)
_TEXT_LIST_KEYS = ("success_texts", "fail_texts", "done_texts")


def log(msg):
    print(time.strftime("%Y-%m-%d %H:%M:%S"), msg, flush=True)


# --------------------------------------------------------------------------
# 配置
# --------------------------------------------------------------------------
def load_config():
    """读取并校验 config.json，缺省项使用 DEFAULT_CONFIG。"""
    if not os.path.exists(CONFIG_PATH):
        raise SystemExit("找不到配置文件: %s" % CONFIG_PATH)
    try:
        with open(CONFIG_PATH, "r", encoding="utf-8") as f:
            user_cfg = json.load(f)
    except json.JSONDecodeError as e:
        raise SystemExit("config.json 格式错误（第 %d 行第 %d 列）: %s" % (e.lineno, e.colno, e.msg))
    except OSError as e:
        raise SystemExit("读取 config.json 失败: %s" % e)
    if not isinstance(user_cfg, dict):
        raise SystemExit("config.json 顶层必须是 JSON 对象")

    cfg = dict(DEFAULT_CONFIG)
    cfg.update({k: v for k, v in user_cfg.items() if v not in (None, "")})
    _check_config(cfg)
    return cfg


def _check_config(cfg):
    for key in ("homepage", "user", "password"):
        if not str(cfg.get(key) or "").strip():
            raise SystemExit("config.json 缺少必填项: %s" % key)
    if not re.match(r"^https?://", str(cfg["homepage"])):
        raise SystemExit("config.json 的 homepage 必须是 http(s) 地址")

    for key in _POSITIVE_INT_KEYS:
        cfg[key] = _to_int(cfg, key)
        if cfg[key] <= 0:
            raise SystemExit("config.json 的 %s 必须大于 0" % key)
    for key in _NON_NEGATIVE_INT_KEYS:
        cfg[key] = _to_int(cfg, key)
        if cfg[key] < 0:
            raise SystemExit("config.json 的 %s 不能为负数" % key)

    for key in _TEXT_KEYS:
        if not isinstance(cfg[key], str) or not cfg[key].strip():
            raise SystemExit("config.json 的 %s 必须是非空字符串" % key)
        cfg[key] = cfg[key].strip()

    for key in _TEXT_LIST_KEYS:
        value = cfg[key]
        if isinstance(value, str):
            value = [value]
        if not isinstance(value, list) or not value or not all(
            isinstance(v, str) and v.strip() for v in value
        ):
            raise SystemExit("config.json 的 %s 必须是非空字符串数组" % key)
        cfg[key] = value

    _check_tasks(cfg)

    cfg["headless"] = bool(cfg.get("headless"))
    if cfg.get("driver_path") and not os.path.exists(cfg["driver_path"]):
        raise SystemExit("config.json 的 driver_path 不存在: %s" % cfg["driver_path"])


def _to_int(cfg, key):
    try:
        return int(cfg[key])
    except (TypeError, ValueError):
        raise SystemExit("config.json 的 %s 必须是整数，当前值: %r" % (key, cfg[key]))


def _check_tasks(cfg):
    """校验 cron 任务列表：id 对应后台处理函数，cron 为周期，字段按任务类型校验。"""
    tasks = cfg["cron"]
    if not isinstance(tasks, list) or not tasks:
        raise SystemExit("config.json 的 cron 必须是非空任务数组（每项含 id、cron）")

    seen_ids = set()
    for index, task in enumerate(tasks, 1):
        if not isinstance(task, dict):
            raise SystemExit("config.json 的 cron 第 %d 项必须是对象" % index)
        task_id = task.get("id")
        if not isinstance(task_id, str) or not task_id.strip():
            raise SystemExit("config.json 的 cron 第 %d 项缺少合法的 id" % index)
        task_id = task_id.strip()
        if task_id not in TASK_HANDLERS:
            raise SystemExit(
                "config.json 的 cron 任务 id 未知: %r（可用: %s）"
                % (task_id, "、".join(TASK_HANDLERS))
            )
        if task_id in seen_ids:
            raise SystemExit("config.json 的 cron 任务 id 重复: %s" % task_id)
        seen_ids.add(task_id)

        try:
            interval = int(task["cron"])
        except (KeyError, TypeError, ValueError):
            raise SystemExit("config.json 的 cron 任务[%s] 的 cron 必须是整数" % task_id)
        if interval <= 0:
            raise SystemExit("config.json 的 cron 任务[%s] 的 cron 必须大于 0" % task_id)

        if task_id == "chat":
            texts = task.get("input_text")
            if isinstance(texts, str):
                texts = [texts]
            if not isinstance(texts, list) or not texts or not all(
                isinstance(v, str) and v.strip() for v in texts
            ):
                raise SystemExit(
                    "config.json 的 cron 任务[%s] 的 input_text 必须是非空字符串数组" % task_id
                )
            task["input_text"] = texts
        elif task_id == "daily_signin":
            url = str(task.get("url") or "").strip()
            if not re.match(r"^https?://", url):
                raise SystemExit("config.json 的 cron 任务[%s] 的 url 必须是 http(s) 地址" % task_id)
            task["url"] = url

        task["id"] = task_id
        task["cron"] = interval
    cfg["cron"] = tasks


# --------------------------------------------------------------------------
# 浏览器
# --------------------------------------------------------------------------
class BrowserClosed(Exception):
    """浏览器被外部关闭或会话失效。"""


async def create_browser(cfg):
    """启动本机 Edge（Playwright channel=msedge），返回 (playwright, browser, context, page)。"""
    pw = await async_playwright().start()
    try:
        browser = await pw.chromium.launch(
            channel="msedge",
            headless=cfg["headless"],
            args=["--start-maximized", "--disable-blink-features=AutomationControlled"],
        )
        context = await browser.new_context(no_viewport=not cfg["headless"], locale="zh-CN")
        context.set_default_timeout(10000)
        # 站点为 SPA，首次加载较慢，导航超时与页面就绪超时保持一致
        context.set_default_navigation_timeout(cfg["app_ready_timeout"] * 1000)
        page = await context.new_page()
        return pw, browser, context, page
    except Exception as e:
        try:
            await pw.stop()
        except Exception:
            pass
        raise RuntimeError("启动 Edge 失败（Playwright）: %s" % str(e).split("\n")[0])


async def ensure_browser(page):
    """确认浏览器会话可用，被外部关闭时抛出 BrowserClosed。"""
    try:
        if page.is_closed():
            raise BrowserClosed("浏览器窗口已关闭")
        await page.evaluate("1")  # 与浏览器通信，进程退出时会抛异常
    except BrowserClosed:
        raise
    except Exception:
        raise BrowserClosed("浏览器会话已失效")


# --------------------------------------------------------------------------
# Cookie
# --------------------------------------------------------------------------
_COOKIE_KEYS = ("name", "value", "domain", "path", "expires", "httpOnly", "secure", "sameSite")


async def save_cookies(context):
    """保存全部 cookie（含跨域），失败只记录日志不影响主流程。"""
    try:
        cookies = await context.cookies()
    except Exception as e:
        log("读取 cookie 失败: %s" % str(e).split("\n")[0])
        return False
    if not cookies:
        log("警告：当前没有可保存的 cookie")
        return False
    try:
        with open(COOKIE_PATH, "w", encoding="utf-8") as f:
            json.dump(cookies, f, ensure_ascii=False)
    except OSError as e:
        log("保存 cookie 失败: %s" % e)
        return False
    log("已保存 cookie（%d 条）" % len(cookies))
    return True


async def apply_cookies(context):
    """加载本地 cookie，成功返回 True。"""
    if not os.path.exists(COOKIE_PATH):
        return False
    try:
        with open(COOKIE_PATH, "r", encoding="utf-8") as f:
            cookies = json.load(f)
    except (OSError, json.JSONDecodeError) as e:
        log("cookie 文件不可用: %s" % e)
        return False
    if not isinstance(cookies, list) or not cookies:
        log("cookie 文件内容为空或格式不对")
        return False
    try:
        cookies = [
            {k: c[k] for k in _COOKIE_KEYS if k in c}
            for c in cookies
            if isinstance(c, dict) and c.get("name")
        ]
        if not cookies:
            log("cookie 文件内容为空或格式不对")
            return False
        await context.add_cookies(cookies)
    except Exception as e:
        log("写入 cookie 失败: %s" % str(e).split("\n")[0])
        return False
    log("已加载 cookie（%d 条）" % len(cookies))
    return True


# --------------------------------------------------------------------------
# 页面状态
# --------------------------------------------------------------------------
async def body_text(page):
    try:
        return await page.locator("body").inner_text(timeout=5000) or ""
    except Exception:
        return ""


async def wait_app_ready(page, timeout):
    """等待进入已登录的应用页面；已跳转登录页时立即返回 False，交由登录流程处理。"""
    end = time.time() + timeout
    while time.time() < end:
        try:
            if "login" in page.url:
                return False
            if await page.locator(STATUS_SELECTOR).count():
                return True
            if await page.locator("[role='textbox']").count():
                return True
        except Exception:
            pass
        await asyncio.sleep(1)
    return False

async def loc_element(page,selector,index=0):
    loc = page.locator(selector)
    if await loc.count() == 0:
        return None
    
    return loc.first if index==0 else loc
    
async def _ensure_computer_button(page):
    """返回电脑类型按钮；不在页面中（侧边栏收起）时展开一次侧边栏再查找。"""
    el = await loc_element(page, COMPUTER_SELECTOR)
    if el:
        return el
    btn = await loc_element(page, COMPUTER_CONFIG['panel_close_selector'])
    if btn:
        log("展开侧边栏")
        await btn.click()
        await asyncio.sleep(1)
    return await loc_element(page, COMPUTER_SELECTOR)


async def _read_computer_type(page):
    """读取当前云电脑类型文本，如“专属云电脑”“即用云服务”，失败返回 None。"""
    el = await _ensure_computer_button(page)
    if not el:
        return None
    text = (await el.inner_text(timeout=3000) or "").strip()
    if not text:
        text = (await el.get_attribute("aria-label") or "").strip()
    return text or None


async def _close_computer_dialog(page):
    """关闭电脑类型切换弹窗，避免遮挡后续操作。"""
    if await loc_element(page, COMPUTER_CONFIG['dialog_selector']):
        try:
            await page.keyboard.press("Escape")
        except Exception:
            pass
        await asyncio.sleep(0.5)


async def switch_computer(page):
    """确保云电脑类型为“专属云电脑”，成功（含本就满足）返回 True。

    仅在进入监控前执行一次；切换后等待电脑类型文本变为目标值才判定成功，
    失败时关闭弹窗，避免反复提交切换请求导致云桌面反复重连、分辨率变化。
    """
    try:
        current = await _read_computer_type(page)
        if current is None:
            log("读取电脑类型失败: 未找到元素 %s" % COMPUTER_SELECTOR)
            return False
        if current == COMPUTER_CONFIG['title']:
            log("云电脑类型：%s" % current)
            return False

        log("当前云电脑类型：%s，切换到 %s" % (current, COMPUTER_CONFIG['title']))
        el = await _ensure_computer_button(page)
        await el.click()
        await asyncio.sleep(2)

        option = await loc_element(page, COMPUTER_CONFIG['input_selector'])
        if not option:
            log("切换弹窗未找到选项: %s" % COMPUTER_CONFIG['input_selector'])
            await _close_computer_dialog(page)
            return False
        await option.click()
        await asyncio.sleep(0.5)

        confirm = await loc_element(page, COMPUTER_CONFIG['confirm_selector'])
        if not confirm:
            log("切换弹窗未找到确认按钮")
            await _close_computer_dialog(page)
            return False
        await confirm.click()

        # 等待切换生效：电脑类型按钮文本变为目标类型
        end = time.time() + COMPUTER_CONFIG['switch_timeout']
        while time.time() < end:
            await asyncio.sleep(1)
            if await _read_computer_type(page) == COMPUTER_CONFIG['title']:
                log("已切换到 %s" % COMPUTER_CONFIG['title'])
                return True
        log(
            "切换 %s 超时（当前仍为 %s）"
            % (COMPUTER_CONFIG['title'], await _read_computer_type(page))
        )
        await _close_computer_dialog(page)
        return False
    except Exception as e:
        log("切换云电脑异常: %s" % str(e).split("\n")[0])
        return False


async def cancel_pin_preview(page, timeout=5):
    """取消固定“云端环境只读预览”窗口（首次进入专属云电脑时会出现并处于固定状态）。"""
    end = time.time() + timeout
    while True:
        btn = await loc_element(page, COMPUTER_CONFIG['unpin_selector'])
        if btn:
            try:
                await btn.click()
                log("已取消固定预览")
                await asyncio.sleep(0.5)
                return True
            except Exception as e:
                log("取消固定预览失败: %s" % str(e).split("\n")[0])
                return False
        if time.time() >= end:
            return False
        await asyncio.sleep(0.5)


async def parse_status(page):
    """返回云电脑状态文本，如“运行中”“连接中”；找不到元素或读取失败返回 None。"""
    try:
        loc = page.locator(STATUS_SELECTOR)
        if await loc.count() == 0:
            return None
        el = loc.first
        text = (await el.inner_text(timeout=3000) or "").strip()
        if not text:
            text = await el.get_attribute("aria-label") or ""
    except Exception as e:
        log("读取云电脑状态失败: %s" % str(e).split("\n")[0])
        return None
    for sep in ("：", ":"):
        if sep in text:
            text = text.split(sep, 1)[1]
            break
    return text.strip()


async def dismiss_mask(page, cfg):
    """首次登录后可能出现引导遮罩（按钮 innerText 为“开始体验”），在超时时间内等待并点击关闭。"""
    keyword = cfg["mask_button_text"]
    end = time.time() + cfg["mask_timeout"]
    while True:
        try:
            btns = page.locator("button")
            total = await btns.count()
            for i in range(total):
                btn = btns.nth(i)
                try:
                    if not await btn.is_visible():
                        continue
                    label = await btn.inner_text(timeout=2000) or ""
                except Exception:
                    continue
                if keyword in label:
                    await btn.evaluate("el => el.click()")
                    log("检测到引导遮罩，已点击“%s”" % keyword)
                    await asyncio.sleep(cfg["mask_wait"])
                    return True
        except Exception as e:
            log("处理遮罩异常: %s" % str(e).split("\n")[0])
        if time.time() >= end:
            return False
        await asyncio.sleep(0.5)


async def refresh_page(page, cfg, context):
    """刷新页面并恢复可用状态，失败返回 False。"""
    try:
        await page.reload(wait_until="domcontentloaded")
    except Exception as e:
        log("刷新页面失败: %s" % str(e).split("\n")[0])
        return False
    await asyncio.sleep(cfg["page_wait"])
    if not await ensure_ready(page, cfg, context):
        log("刷新后页面未就绪")
        return False
    await asyncio.sleep(cfg["mask_wait"])
    return True


# --------------------------------------------------------------------------
# 登录（含滑块验证码）
# --------------------------------------------------------------------------
def _b64_image(src):
    return cv2.imdecode(
        np.frombuffer(base64.b64decode(src.split(",", 1)[1]), np.uint8), cv2.IMREAD_COLOR
    )


async def _solve_slider(frame):
    """识别拼图缺口并模拟拖动滑块（验证码在登录 iframe 内），成功返回 True。"""
    try:
        try:
            await frame.locator(".verify-img-panel").wait_for(state="visible", timeout=10000)
        except Exception:
            log("未出现滑块验证码")
            return False

        src = ""
        panel_img = frame.locator(".verify-img-panel img")
        for _ in range(20):
            try:
                src = await panel_img.first.get_attribute("src", timeout=3000) or ""
            except Exception:
                src = ""
            if len(src) > 500:
                break
            await asyncio.sleep(0.5)
        if len(src) <= 500:
            log("未获取到验证码背景图")
            return False

        piece_src = ""
        sub_img = frame.locator(".verify-sub-block img")
        for _ in range(20):
            try:
                piece_src = await sub_img.first.get_attribute("src", timeout=3000) or ""
            except Exception:
                piece_src = ""
            if len(piece_src) > 500:
                break
            await asyncio.sleep(0.5)
        if len(piece_src) <= 500:
            log("未获取到验证码拼图块")
            return False

        bg = _b64_image(src)
        piece = _b64_image(piece_src)
        if bg is None or piece is None:
            log("验证码图片解码失败")
            return False

        # 拼图块的实体区域（黑色为透明背景）
        mask = piece.astype(np.float32).max(axis=2) > 25
        px, py = cv2.boundingRect(mask.astype(np.uint8))[:2]

        # 背景中白色描边即缺口，选择与拼图块同一水平位置的那个
        gray = cv2.cvtColor(bg, cv2.COLOR_BGR2GRAY)
        contours, _ = cv2.findContours(
            ((gray > 235).astype(np.uint8)) * 255, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE
        )
        gaps = [
            cv2.boundingRect(c)
            for c in contours
            if cv2.contourArea(c) > 400 and abs(cv2.boundingRect(c)[1] - py) <= 6
        ]
        if not gaps:
            log("未识别到拼图缺口")
            return False

        box = await frame.locator(".verify-img-panel").bounding_box()
        if not box:
            log("未获取到验证码面板位置")
            return False
        delta = (gaps[0][0] - px) * (box["width"] / float(bg.shape[1]))
        log(
            "拼图块 x=%d y=%d，缺口 x=%d，面板宽=%.1f，图片宽=%d，目标距离=%.1f px"
            % (px, py, gaps[0][0], box["width"], bg.shape[1], delta)
        )

        await frame.evaluate(
            """
            () => {
                const b = document.querySelector('.verify-move-block');
                const r = b.getBoundingClientRect();
                window.__drag = {x: r.left + r.width / 2, y: r.top + r.height / 2};
                b.dispatchEvent(new MouseEvent('mousedown', {bubbles: true, cancelable: true,
                    clientX: window.__drag.x, clientY: window.__drag.y, buttons: 1}));
            }
            """
        )
        # 组件会丢弃最初的若干像素（实测请求 236.5px 只移动 199.8px），
        # 因此按 5px 递进并逐步测量滑块真实位移，到位再松手。
        handle = frame.locator(".verify-move-block")
        hb0 = await handle.bounding_box()
        if not hb0:
            log("未获取到滑块位置")
            return False

        moved = 0.0
        actual = 0.0
        limit = delta + 200
        while actual < delta - 1.5 and moved < limit:
            moved += 5.0
            await frame.evaluate(
                """
                (dx) => {
                    document.dispatchEvent(new MouseEvent('mousemove', {bubbles: true, cancelable: true,
                        clientX: window.__drag.x + dx, clientY: window.__drag.y, buttons: 1}));
                }
                """,
                moved,
            )
            await asyncio.sleep(0.02)
            if moved > 20:
                hb = await handle.bounding_box()
                if hb:
                    actual = hb["x"] - hb0["x"]
        hb = await handle.bounding_box()
        if hb:
            actual = hb["x"] - hb0["x"]
        log("拖动 %.1f px，滑块实际位移 %.1f px，目标 %.1f px" % (moved, actual, delta))
        await asyncio.sleep(0.35)
        await frame.evaluate(
            """
            (dx) => {
                document.dispatchEvent(new MouseEvent('mouseup', {bubbles: true, cancelable: true,
                    clientX: window.__drag.x + dx, clientY: window.__drag.y, buttons: 0}));
            }
            """,
            moved,
        )

        for _ in range(12):
            await asyncio.sleep(0.5)
            try:
                txt = await frame.locator("body").inner_text()
            except Exception:
                txt = ""
            if "验证成功" in txt:
                log("滑块验证成功")
                return True
            if "验证失败" in txt:
                log("滑块验证失败")
                return False
        log("未检测到滑块验证结果")
        return False
    except Exception as e:
        log("滑块处理失败: %s" % str(e).split("\n")[0])
        return False


async def do_login(page, cfg, context):
    """账号登录，成功后返回 True。"""
    log("未登录，开始账号登录")
    if "login" not in page.url:
        log("打开首页：%s" % cfg["homepage"])
        await page.goto(cfg["homepage"], wait_until="commit")
        await asyncio.sleep(cfg["page_wait"])

    log("等待登录表单加载…")
    try:
        frame = None
        end = time.time() + cfg["login_timeout"]
        while time.time() < end and frame is None:
            for f in page.frames[1:]:
                try:
                    if await f.locator("xpath=//*[contains(text(),'账号登录')]").count():
                        frame = f
                        break
                except Exception:
                    continue
            if frame is None:
                await asyncio.sleep(1)
        if frame is None:
            log("登录页未找到登录表单 iframe（当前地址: %s）" % page.url)
            return False
        await asyncio.sleep(2)

        tabs = frame.locator("xpath=//*[contains(text(),'账号登录')]")
        if await tabs.count() == 0:
            log("登录页未找到“账号登录”页签")
            return False
        await tabs.first.evaluate("el => el.click()")
        await asyncio.sleep(2)

        await frame.locator("input[placeholder='用户名']").fill(cfg["user"])
        await frame.locator("input[placeholder='密码']").fill(cfg["password"])
        checkbox = frame.locator("input[type='checkbox']").first
        if not await checkbox.is_checked():
            await checkbox.evaluate("el => el.click()")
        await asyncio.sleep(0.3)
    except Exception as e:
        log("登录表单操作失败: %s" % str(e).split("\n")[0])
        return False

    solved = False
    for attempt in range(1, cfg["login_retry"] + 1):
        log("提交登录（第 %d/%d 次）" % (attempt, cfg["login_retry"]))
        try:
            await frame.locator("button:has-text('登录')").first.evaluate("el => el.click()")
            await asyncio.sleep(2.5)
            if "login" not in page.url:
                solved = True
                break
            if await _solve_slider(frame):
                solved = True
                break
            refresh_btn = frame.locator(".verify-refresh")
            if await refresh_btn.count():
                await refresh_btn.first.evaluate("el => el.click()")
            await asyncio.sleep(2)
        except Exception as e:
            log("登录提交异常: %s" % str(e).split("\n")[0])
            await asyncio.sleep(2)
    if not solved:
        log("验证码未通过（已重试 %d 次），继续等待页面跳转" % cfg["login_retry"])

    end = time.time() + cfg["login_timeout"]
    while time.time() < end:
        try:
            if "login" not in page.url and await wait_app_ready(page, cfg["app_ready_timeout"]):
                log("登录成功")
                return True
        except Exception as e:
            log("检查登录状态异常: %s" % str(e).split("\n")[0])
        await asyncio.sleep(2)
    log("登录失败（可能账号密码错误、验证码未通过或网络异常）")
    return False


async def ensure_ready(page, cfg, context):
    """确保处于已登录的应用页面；必要时自动登录。"""
    if not await wait_app_ready(page, cfg["ready_check_timeout"]):
        if not await do_login(page, cfg, context):
            return False
        await save_cookies(context)
    await dismiss_mask(page, cfg)
    return True


# --------------------------------------------------------------------------
# 定时任务
# --------------------------------------------------------------------------
def _base_marks(body, cfg):
    """记录提交前页面已有文本的计数，用于只统计新增内容。"""
    return {
        "success": {t: body.count(t) for t in cfg["success_texts"]},
        "done": {t: body.count(t) for t in cfg["done_texts"]},
        "fail": {t: body.count(t) for t in cfg["fail_texts"]},
        "exit": body.count(cfg["exit_code_keyword"]),
        "ctx": body.count(cfg["context_text"]),
        "time": time.time(),
    }


def _judge(body, base, cfg):
    """返回 'ok' / 'fail' / None（继续等待）。"""
    keyword = cfg["exit_code_keyword"]
    segments = body.split(keyword)[1:]
    for seg in segments[base["exit"]:]:
        m = re.match(r"[\s:：（）()]*(-?\d+)", seg)
        if not m:
            continue
        if m.group(1).startswith("0"):
            log("检测到%s %s" % (keyword, m.group(1)))
            return "ok"
        log("检测到%s异常: %s" % (keyword, m.group(1)))
        return "fail"

    for text in cfg["success_texts"]:
        if body.count(text) > base["success"][text]:
            log("检测到“%s”" % text)
            return "ok"
    for text in cfg["fail_texts"]:
        if body.count(text) > base["fail"][text]:
            log("检测到失败信息: %s" % text)
            return "fail"
    for text in cfg["done_texts"]:
        if body.count(text) > base["done"][text]:
            log("本轮已执行完毕（未读取到%s，按完成判定）" % keyword)
            return "ok"
    if (
        body.count(cfg["context_text"]) > base["ctx"]
        and time.time() - base["time"] >= cfg["context_wait"]
    ):
        log("回复已生成（未读取到%s，按完成判定）" % keyword)
        return "ok"
    return None


async def run_cron_once(page, cfg, text):
    """输入一次指令并等待结果，成功返回 True。"""
    await dismiss_mask(page, cfg)
    base = _base_marks(await body_text(page), cfg)

    boxes = page.locator("div[role='textbox']")
    if await boxes.count() == 0:
        boxes = page.locator("[role='textbox']")
    if await boxes.count() == 0:
        log("未找到 role=textbox 输入框")
        return False
    box = boxes.first

    try:
        # 云电脑视频层可能遮挡输入框，用 JS 聚焦后再用键盘输入
        await box.evaluate(
            "el => {el.scrollIntoView({block:'center'}); el.focus();}"
        )
        await asyncio.sleep(0.3)
        await page.keyboard.press("Control+A")
        await page.keyboard.press("Backspace")
        await page.keyboard.type(text)
        await asyncio.sleep(0.3)
        typed = (await box.inner_text(timeout=3000) or "").strip()
        if text.strip() and text.strip() not in typed:
            log("输入框内容写入失败: %s" % typed)
            return False
        await page.keyboard.press("Enter")
    except Exception as e:
        log("输入或提交指令失败: %s" % str(e).split("\n")[0])
        return False
    log("已提交指令，等待响应...")

    deadline = time.time() + cfg["wait_timeout"]
    while time.time() < deadline:
        await ensure_browser(page)
        await asyncio.sleep(2)
        try:
            result = _judge(await body_text(page), base, cfg)
        except Exception as e:
            log("解析回复异常: %s" % e)
            return False
        if result == "ok":
            return True
        if result == "fail":
            return False
    log("等待响应超时（%d 秒），判定失败" % cfg["wait_timeout"])
    return False


async def run_chat_task(page, cfg, context, task):
    """向对话框发送随机指令，失败时刷新页面重试。"""
    text = random.choice(task["input_text"])
    log("任务[%s] 本次随机指令：%s" % (task["id"], text))
    for attempt in range(1, cfg["cron_retry"] + 1):
        log("任务[%s] 执行定时任务（第 %d/%d 次）" % (task["id"], attempt, cfg["cron_retry"]))
        try:
            if await run_cron_once(page, cfg, text):
                return True
        except Exception as e:
            log("定时任务异常: %s" % str(e).split("\n")[0])
        if attempt < cfg["cron_retry"]:
            log("刷新页面后重试")
            if not await refresh_page(page, cfg, context):
                log("页面不可用，停止本轮剩余重试")
                break
    return False


async def _find_signin_card(page, cfg):
    """定位签到卡片：包含“每日登录积分”的最近卡片容器，未找到返回 None。"""
    spans = page.locator(
        "xpath=//span[contains(normalize-space(.),'%s')]" % cfg["signin_score_text"]
    )
    total = await spans.count()
    for i in range(min(total, 5)):
        try:
            span = spans.nth(i)
            if not await span.is_visible():
                continue
            cards = span.locator("xpath=ancestor::div[contains(@class,'activity-item')]")
            if await cards.count():
                return cards.first
            node = span
            for _ in range(8):
                node = node.locator("xpath=..")
                btns = node.locator("button, [role='button']")
                count = await btns.count()
                for j in range(count):
                    if await btns.nth(j).is_visible():
                        return node
        except Exception:
            continue
    return None


async def _click_signin(card, cfg):
    """在签到卡片内点击领取控件，返回被点击元素文本；找不到返回 None。"""
    btns = card.locator("button, [role='button']")
    count = await btns.count()
    for i in range(count):
        btn = btns.nth(i)
        if await btn.is_visible():
            await btn.evaluate("el => el.click()")
            return await btn.inner_text(timeout=2000) or "button"
    candidates = card.locator(
        "xpath=.//*[self::span or self::button][contains(normalize-space(.),'%s')]"
        % cfg["signin_claim_text"]
    )
    count = await candidates.count()
    for i in range(count):
        el = candidates.nth(i)
        if await el.is_visible() and len((await el.inner_text(timeout=2000) or "").strip()) <= 12:
            await el.evaluate("el => el.click()")
            return await el.inner_text(timeout=2000)
    return None


async def run_signin_task(page, cfg, context, task):
    """每日自动签到：新标签页打开福利页，未领取则点击领取，完成后关闭标签页。"""
    url = task["url"]
    log("任务[%s] 打开签到页：%s" % (task["id"], url))
    signin_page = None
    try:
        signin_page = await context.new_page()
        await signin_page.goto(url, wait_until="domcontentloaded")
        await asyncio.sleep(cfg["page_wait"])

        end = time.time() + cfg["signin_timeout"]
        card = None
        while time.time() < end:
            card = await _find_signin_card(signin_page, cfg)
            if card is not None:
                break
            await asyncio.sleep(1)
        if card is None:
            log("任务[%s] 未找到“%s”卡片" % (task["id"], cfg["signin_score_text"]))
            return False

        text = (await card.inner_text(timeout=3000) or "").strip()
        log("任务[%s] 签到卡片内容：%s" % (task["id"], text.replace("\n", " | ")))
        if cfg["signin_claimed_text"] in text:
            log("任务[%s] 今日已领取，直接返回" % task["id"])
            return True

        clicked = await _click_signin(card, cfg)
        if clicked is None:
            log("任务[%s] 未找到领取控件" % task["id"])
            return False
        log("任务[%s] 已点击领取：%s" % (task["id"], clicked))
        await asyncio.sleep(cfg["mask_wait"])

        card = await _find_signin_card(signin_page, cfg)
        if card is not None and cfg["signin_claimed_text"] in (
            await card.inner_text(timeout=3000) or ""
        ):
            log("任务[%s] 签到成功" % task["id"])
        else:
            log(
                "任务[%s] 已执行领取，未读取到“%s”，请人工确认"
                % (task["id"], cfg["signin_claimed_text"])
            )
        return True
    except Exception as e:
        log("任务[%s] 签到异常: %s" % (task["id"], str(e).split("\n")[0]))
        return False
    finally:
        try:
            if signin_page is not None and not signin_page.is_closed():
                await signin_page.close()
            await ensure_ready(page, cfg, context)
        except Exception as e:
            log("任务[%s] 关闭标签页异常: %s" % (task["id"], str(e).split("\n")[0]))


# 任务 id 与后台处理函数的对应关系，config.json 中的 id 必须是这里的键
TASK_HANDLERS = {
    "chat": run_chat_task,
    "daily_signin": run_signin_task,
}


async def run_cron(page, cfg, context, task):
    """按任务 id 分派到对应的处理函数。"""
    handler = TASK_HANDLERS.get(task["id"])
    if handler is None:
        log("未知任务 id: %s" % task["id"])
        return False
    return await handler(page, cfg, context, task)


# --------------------------------------------------------------------------
# 主循环
# --------------------------------------------------------------------------
async def run(page, cfg, context):
    # 先加载 cookie 再打开首页，避免已登录状态下 SPA 沿用未登录的初始状态
    await apply_cookies(context)
    log("打开首页：%s" % cfg["homepage"])
    await page.goto(cfg["homepage"], wait_until="commit")
    log("页面已响应，等待应用渲染…")
    await asyncio.sleep(cfg["page_wait"])

    if not await wait_app_ready(page, cfg["app_ready_timeout"]):
        if not await do_login(page, cfg, context):
            raise RuntimeError("登录失败")
        await save_cookies(context)
    await dismiss_mask(page, cfg)
    # 进入监控前仅执行一次电脑类型切换，避免状态检查/任务执行中反复切换导致云桌面反复重连
    if await switch_computer(page):
        await asyncio.sleep(5)
        await cancel_pin_preview(page)

    log(
        "进入监控，状态检查间隔 %d 秒，任务数 %d"
        % (cfg["status_interval"], len(cfg["cron"]))
    )
    conn_wait = 0
    next_status = time.monotonic() + cfg["status_interval"]
    schedules = [{"task": task, "next": time.monotonic()} for task in cfg["cron"]]

    while True:
        # 浏览器可能被外部关闭，每轮先确认会话可用，异常则退出重新打开
        await ensure_browser(page)
        now = time.monotonic()
        
        # 6. 定期检查云电脑状态
        if now >= next_status:
            next_status = now + cfg["status_interval"]
            status = await parse_status(page)
            abnormal = False
            if status and cfg["status_running"] in status:
                conn_wait = 0
                log("云电脑状态：%s" % status)
            elif status and cfg["status_connecting"] in status:
                conn_wait += 1
                log("云电脑状态：%s（第 %d 次）" % (status, conn_wait))
                if conn_wait > 1:
                    abnormal = True
            else:
                log("云电脑状态异常：%s" % status)
                abnormal = True

            if abnormal:
                log("状态异常，刷新页面")
                conn_wait = 0
                await refresh_page(page, cfg, context)

        # 5. 定时任务：各任务按自己的周期执行，仅“运行中”时执行，否则按状态检查间隔重试
        for item in schedules:
            if now < item["next"]:
                continue
            task = item["task"]
            status = await parse_status(page)
            if status and cfg["status_running"] in status:
                if not await run_cron(page, cfg, context, task):
                    log("任务[%s] 本轮未成功" % task["id"])
                item["next"] = time.monotonic() + task["cron"]
                log(
                    "任务[%s] 下次执行：%s"
                    % (
                        task["id"],
                        time.strftime(
                            "%Y-%m-%d %H:%M:%S", time.localtime(time.time() + task["cron"])
                        ),
                    )
                )
            else:
                log(
                    "云电脑当前状态为 %s，任务[%s] %d 秒后重试"
                    % (status, task["id"], cfg["status_interval"])
                )
                item["next"] = now + cfg["status_interval"]

        await asyncio.sleep(1)


async def amain():
    cfg = load_config()
    while True:
        pw = browser = context = page = None
        try:
            pw, browser, context, page = await create_browser(cfg)
            await run(page, cfg, context)
        except KeyboardInterrupt:
            log("手动退出")
            break
        except BrowserClosed as e:
            log("%s，%d 秒后重新打开浏览器并登录" % (e, cfg["restart_delay"]))
            await asyncio.sleep(cfg["restart_delay"])
        except Exception as e:
            log("运行异常: %s，%d 秒后重启浏览器" % (str(e).split("\n")[0], cfg["restart_delay"]))
            log(traceback.format_exc().strip())
            await asyncio.sleep(cfg["restart_delay"])
        finally:
            try:
                if browser is not None:
                    await browser.close()
            except Exception:
                pass
            try:
                if pw is not None:
                    await pw.stop()
            except Exception:
                pass
    return 0


def main():
    try:
        return asyncio.run(amain())
    except KeyboardInterrupt:
        log("手动退出")
        return 0


if __name__ == "__main__":
    sys.exit(main())

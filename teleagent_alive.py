# -*- coding: utf-8 -*-
"""TeleAgent 云电脑保活脚本

流程：
1. 打开 TeleAgent 首页，若本地存在 teleagent.cookie 则加载；
2. 未登录时使用 config.json 中的账号密码登录（含滑块验证码自动识别），成功后保存 cookie；
3. 登录后检查 aria-label 含“云电脑状态：”的元素，文本为“运行中”时执行定时任务；
4. 定时任务：从 input_text 数组中随机取一条，向 role="textbox" 输入并回车，等待响应，成功文本包含“查询正常完成 / 退出码 0”，
   失败则刷新页面重试；
5. cron 为任务列表，每项含 id、cron（周期秒数），id 对应 TASK_HANDLERS 中的处理函数：
   chat（向对话框发送随机指令）、daily_signin（新标签页每日签到）；
6. 每隔 status_interval 秒检查一次云电脑状态：运行中正常；连接中累计等待次数；连续两次连接中或其它文本视为异常，刷新页面。

所有可调参数（间隔、超时、重试次数、识别文本等）均在 config.json 中配置，缺省值见 DEFAULT_CONFIG。
"""

import base64
import json
import os
import random
import re
import sys
import time
import traceback
import urllib.request
import zipfile

import cv2
import numpy as np
from selenium import webdriver
from selenium.common.exceptions import SessionNotCreatedException, WebDriverException
from selenium.webdriver.common.action_chains import ActionChains
from selenium.webdriver.common.by import By
from selenium.webdriver.common.keys import Keys
from selenium.webdriver.edge.options import Options
from selenium.webdriver.edge.service import Service

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.path.join(BASE_DIR, "config.json")
COOKIE_PATH = os.path.join(BASE_DIR, "teleagent.cookie")
DRIVER_CACHE = os.path.join(BASE_DIR, ".drivers")

STATUS_XPATH = "//*[contains(@aria-label,'云电脑状态')]"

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
# 浏览器 / 驱动
# --------------------------------------------------------------------------
def _download_driver(version):
    """Selenium Manager 下载驱动失败时，从微软官方站点按浏览器版本下载。"""
    exe = os.path.join(DRIVER_CACHE, version, "msedgedriver.exe")
    if os.path.exists(exe):
        return exe
    os.makedirs(os.path.dirname(exe), exist_ok=True)
    url = "https://msedgedriver.microsoft.com/{0}/edgedriver_win64.zip".format(version)
    zip_path = os.path.join(os.path.dirname(exe), "edgedriver.zip")
    log("下载 Edge 驱动: " + url)
    try:
        urllib.request.urlretrieve(url, zip_path)
        with zipfile.ZipFile(zip_path) as z:
            z.extractall(os.path.dirname(exe))
    except Exception as e:
        if os.path.exists(zip_path):
            try:
                os.remove(zip_path)
            except OSError:
                pass
        raise RuntimeError("下载或解压 Edge 驱动失败（浏览器版本 %s）: %s" % (version, e))
    if not os.path.exists(exe):
        raise RuntimeError("驱动解压后未找到 msedgedriver.exe: %s" % exe)
    return exe


def create_driver(cfg):
    opts = Options()
    opts.add_argument("--no-sandbox")
    opts.add_argument("--disable-gpu")
    opts.add_argument("--start-maximized")
    opts.add_argument("--disable-blink-features=AutomationControlled")
    if cfg["headless"]:
        opts.add_argument("--headless=new")
        opts.add_argument("--window-size=1600,1000")

    driver_path = cfg.get("driver_path")
    if driver_path:
        return webdriver.Edge(options=opts, service=Service(driver_path))
    try:
        return webdriver.Edge(options=opts)
    except SessionNotCreatedException as e:
        m = re.search(r"Current browser version is ([0-9.]+)", str(e))
        if not m:
            raise RuntimeError(
                "浏览器与驱动版本不匹配，且无法解析浏览器版本: %s" % str(e).split("\n")[0]
            )
        log(f"Selenium Manager 不可用，按浏览器版本{m.group(1)}下载驱动")
        return webdriver.Edge(options=opts, service=Service(_download_driver(m.group(1))))


# --------------------------------------------------------------------------
# Cookie
# --------------------------------------------------------------------------
def save_cookies(driver):
    """保存全部 cookie（含跨域），失败只记录日志不影响主流程。"""
    try:
        cookies = driver.execute_cdp_cmd("Network.getAllCookies", {})["cookies"]
    except (WebDriverException, KeyError) as e:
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


def apply_cookies(driver):
    """加载本地 cookie，成功返回 True。"""
    if not os.path.exists(COOKIE_PATH):
        log(f"not found cookie file:{COOKIE_PATH}")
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
        driver.execute_cdp_cmd("Network.setCookies", {"cookies": cookies})
    except WebDriverException as e:
        log("写入 cookie 失败: %s" % str(e).split("\n")[0])
        return False
    log("已加载 cookie（%d 条）" % len(cookies))
    return True


# --------------------------------------------------------------------------
# 页面状态
# --------------------------------------------------------------------------
def body_text(driver):
    try:
        return driver.find_element(By.TAG_NAME, "body").text or ""
    except WebDriverException:
        return ""


def wait_app_ready(driver, timeout):
    """等待进入已登录的应用页面。"""
    end = time.time() + timeout
    while time.time() < end:
        try:
            if "login" not in driver.current_url and (
                driver.find_elements(By.XPATH, STATUS_XPATH)
                or driver.find_elements(By.CSS_SELECTOR, "[role='textbox']")
            ):
                return True
        except WebDriverException:
            pass
        time.sleep(1)
    return False


def parse_status(driver):
    """返回云电脑状态文本，如“运行中”“连接中”；找不到元素或读取失败返回 None。"""
    try:
        els = driver.find_elements(By.XPATH, STATUS_XPATH)
        if not els:
            return None
        el = els[0]
        text = (el.get_attribute("innerText") or el.text or "").strip()
        if not text:
            text = el.get_attribute("aria-label") or ""
    except WebDriverException as e:
        log("读取云电脑状态失败: %s" % str(e).split("\n")[0])
        return None
    for sep in ("：", ":"):
        if sep in text:
            text = text.split(sep, 1)[1]
            break
    return text.strip()


def dismiss_mask(driver, cfg):
    """首次登录后可能出现引导遮罩（按钮 innerText 为“开始体验”），在超时时间内等待并点击关闭。"""
    keyword = cfg["mask_button_text"]
    end = time.time() + cfg["mask_timeout"]
    while True:
        try:
            driver.switch_to.default_content()
            for btn in driver.find_elements(By.TAG_NAME, "button"):
                if not btn.is_displayed():
                    continue
                label = btn.get_attribute("innerText") or ""
                if keyword in label:
                    driver.execute_script("arguments[0].click()", btn)
                    log("检测到引导遮罩，已点击“%s”" % keyword)
                    time.sleep(cfg["mask_wait"])
                    return True
        except WebDriverException as e:
            log("处理遮罩异常: %s" % str(e).split("\n")[0])
        if time.time() >= end:
            return False
        time.sleep(0.5)


def refresh_page(driver, cfg):
    """刷新页面并恢复可用状态，失败返回 False。"""
    try:
        driver.switch_to.default_content()
        driver.refresh()
    except WebDriverException as e:
        log("刷新页面失败: %s" % str(e).split("\n")[0])
        return False
    time.sleep(cfg["page_wait"])
    if not ensure_ready(driver, cfg):
        log("刷新后页面未就绪")
        return False
    time.sleep(cfg["mask_wait"])
    return True


# --------------------------------------------------------------------------
# 登录（含滑块验证码）
# --------------------------------------------------------------------------
def _b64_image(src):
    return cv2.imdecode(
        np.frombuffer(base64.b64decode(src.split(",", 1)[1]), np.uint8), cv2.IMREAD_COLOR
    )


def _solve_slider(driver):
    """识别拼图缺口并模拟拖动滑块，成功返回 True。"""
    try:
        src = ""
        for _ in range(20):
            src = (
                driver.find_element(By.CSS_SELECTOR, ".verify-img-panel img").get_attribute("src")
                or ""
            )
            if len(src) > 500:
                break
            time.sleep(0.5)
        if len(src) <= 500:
            log("未获取到验证码背景图")
            return False

        piece_src = (
            driver.find_element(By.CSS_SELECTOR, ".verify-sub-block img").get_attribute("src")
            or ""
        )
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

        panel = driver.find_element(By.CSS_SELECTOR, ".verify-img-panel").rect
        delta = (gaps[0][0] - px) * (panel["width"] / float(bg.shape[1]))
        log("滑块目标距离: %.1f px" % delta)

        driver.execute_script(
            """
            const b = document.querySelector('.verify-move-block');
            const r = b.getBoundingClientRect();
            window.__drag = {x: r.left + r.width / 2, y: r.top + r.height / 2};
            b.dispatchEvent(new MouseEvent('mousedown', {bubbles: true, cancelable: true,
                clientX: window.__drag.x, clientY: window.__drag.y, buttons: 1}));
            """
        )
        moved = 0.0
        while moved < delta:
            moved = min(delta, moved + 7.0)
            driver.execute_script(
                "document.dispatchEvent(new MouseEvent('mousemove', {bubbles: true, cancelable: true,"
                " clientX: window.__drag.x + arguments[0], clientY: window.__drag.y, buttons: 1}));",
                moved,
            )
            time.sleep(0.02)
        time.sleep(0.35)
        driver.execute_script(
            "document.dispatchEvent(new MouseEvent('mouseup', {bubbles: true, cancelable: true,"
            " clientX: window.__drag.x + arguments[0], clientY: window.__drag.y, buttons: 0}));",
            moved,
        )

        for _ in range(12):
            time.sleep(0.5)
            txt = body_text(driver)
            if "验证成功" in txt:
                log("滑块验证成功")
                return True
            if "验证失败" in txt:
                log("滑块验证失败")
                return False
        log("未检测到滑块验证结果")
        return False
    except (WebDriverException, cv2.error, ValueError) as e:
        log("滑块处理失败: %s" % str(e).split("\n")[0])
        return False


def do_login(driver, cfg):
    """账号登录，成功后返回 True。"""
    log("未登录，开始账号登录")
    driver.switch_to.default_content()
    if "login" not in driver.current_url:
        driver.get(cfg["homepage"])
        time.sleep(cfg["page_wait"])

    try:
        iframes = driver.find_elements(By.TAG_NAME, "iframe")
        if not iframes:
            time.sleep(cfg["page_wait"])
            iframes = driver.find_elements(By.TAG_NAME, "iframe")
        if not iframes:
            log("登录页未找到 iframe，放弃本次登录")
            return False
        driver.switch_to.frame(iframes[0])
        time.sleep(2)

        tabs = driver.find_elements(By.XPATH, "//*[contains(text(),'账号登录')]")
        if not tabs:
            log("登录页未找到“账号登录”页签")
            driver.switch_to.default_content()
            return False
        tabs[0].click()
        time.sleep(2)

        driver.find_element(By.CSS_SELECTOR, "input[placeholder='用户名']").send_keys(cfg["user"])
        driver.find_element(By.CSS_SELECTOR, "input[placeholder='密码']").send_keys(cfg["password"])
        checkbox = driver.find_element(By.CSS_SELECTOR, "input[type='checkbox']")
        if not checkbox.is_selected():
            driver.execute_script("arguments[0].click()", checkbox)
        time.sleep(0.3)
    except WebDriverException as e:
        log("登录表单操作失败: %s" % str(e).split("\n")[0])
        driver.switch_to.default_content()
        return False

    solved = False
    for attempt in range(1, cfg["login_retry"] + 1):
        log("提交登录（第 %d/%d 次）" % (attempt, cfg["login_retry"]))
        try:
            driver.execute_script(
                "arguments[0].click()",
                driver.find_element(By.XPATH, "//button[contains(.,'登录')]"),
            )
            time.sleep(2.5)
            if "login" not in driver.current_url:
                solved = True
                break
            if _solve_slider(driver):
                solved = True
                break
            refresh_btn = driver.find_elements(By.CSS_SELECTOR, ".verify-refresh")
            if refresh_btn:
                driver.execute_script("arguments[0].click()", refresh_btn[0])
            time.sleep(2)
        except WebDriverException as e:
            log("登录提交异常: %s" % str(e).split("\n")[0])
            time.sleep(2)
    if not solved:
        log("验证码未通过（已重试 %d 次），继续等待页面跳转" % cfg["login_retry"])

    driver.switch_to.default_content()
    end = time.time() + cfg["login_timeout"]
    while time.time() < end:
        try:
            if "login" not in driver.current_url and wait_app_ready(
                driver, cfg["app_ready_timeout"]
            ):
                log("登录成功")
                return True
        except WebDriverException as e:
            log("检查登录状态异常: %s" % str(e).split("\n")[0])
        time.sleep(2)
    log("登录失败（可能账号密码错误、验证码未通过或网络异常）")
    return False


def ensure_ready(driver, cfg):
    """确保处于已登录的应用页面；必要时自动登录。"""
    driver.switch_to.default_content()
    if not wait_app_ready(driver, cfg["ready_check_timeout"]):
        if not do_login(driver, cfg):
            return False
        save_cookies(driver)
    dismiss_mask(driver, cfg)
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


def run_cron_once(driver, cfg, text):
    """输入一次指令并等待结果，成功返回 True。"""
    dismiss_mask(driver, cfg)
    base = _base_marks(body_text(driver), cfg)

    boxes = driver.find_elements(By.CSS_SELECTOR, "div[role='textbox']") or driver.find_elements(
        By.CSS_SELECTOR, "[role='textbox']"
    )
    if not boxes:
        log("未找到 role=textbox 输入框")
        return False
    box = boxes[0]

    try:
        # 云电脑视频层可能遮挡输入框，用 JS 聚焦后再用键盘输入
        driver.execute_script(
            "arguments[0].scrollIntoView({block:'center'}); arguments[0].focus();", box
        )
        time.sleep(0.3)
        ActionChains(driver).key_down(Keys.CONTROL).send_keys("a").key_up(Keys.CONTROL).send_keys(
            Keys.BACKSPACE
        ).perform()
        ActionChains(driver).send_keys(text).perform()
        time.sleep(0.3)
        typed = (box.get_attribute("innerText") or "").strip()
        if text.strip() and text.strip() not in typed:
            log("输入框内容写入失败: %s" % typed)
            return False
        ActionChains(driver).send_keys(Keys.ENTER).perform()
    except WebDriverException as e:
        log("输入或提交指令失败: %s" % str(e).split("\n")[0])
        return False
    log("已提交指令，等待响应...")

    deadline = time.time() + cfg["wait_timeout"]
    while time.time() < deadline:
        ensure_browser(driver)
        time.sleep(2)
        try:
            result = _judge(body_text(driver), base, cfg)
        except Exception as e:
            log("解析回复异常: %s" % e)
            return False
        if result == "ok":
            return True
        if result == "fail":
            return False
    log("等待响应超时（%d 秒），判定失败" % cfg["wait_timeout"])
    return False


def run_chat_task(driver, cfg, task):
    """向对话框发送随机指令，失败时刷新页面重试。"""
    text = random.choice(task["input_text"])
    log("任务[%s] 本次随机指令：%s" % (task["id"], text))
    for attempt in range(1, cfg["cron_retry"] + 1):
        log("任务[%s] 执行定时任务（第 %d/%d 次）" % (task["id"], attempt, cfg["cron_retry"]))
        try:
            if run_cron_once(driver, cfg, text):
                return True
        except WebDriverException as e:
            log("定时任务异常: %s" % str(e).split("\n")[0])
        if attempt < cfg["cron_retry"]:
            log("刷新页面后重试")
            if not refresh_page(driver, cfg):
                log("页面不可用，停止本轮剩余重试")
                break
    return False


def _find_signin_card(driver, cfg):
    """定位签到卡片：包含“每日登录积分”的最近卡片容器，未找到返回 None。"""
    spans = driver.find_elements(
        By.XPATH, "//span[contains(normalize-space(.),'%s')]" % cfg["signin_score_text"]
    )
    for span in spans:
        try:
            if not span.is_displayed():
                continue
            cards = span.find_elements(
                By.XPATH, "./ancestor::div[contains(@class,'activity-item')]"
            )
            if cards:
                return cards[0]
            node = span
            for _ in range(8):
                node = node.find_element(By.XPATH, "..")
                btns = node.find_elements(By.CSS_SELECTOR, "button, [role='button']")
                if any(b.is_displayed() for b in btns):
                    return node
        except WebDriverException:
            continue
    return None


def _click_signin(driver, card, cfg):
    """在签到卡片内点击领取控件，返回被点击元素文本；找不到返回 None。"""
    for btn in card.find_elements(By.CSS_SELECTOR, "button, [role='button']"):
        if btn.is_displayed():
            driver.execute_script("arguments[0].click()", btn)
            return btn.text or "button"
    candidates = card.find_elements(
        By.XPATH, ".//*[self::span or self::button][contains(normalize-space(.),'%s')]"
        % cfg["signin_claim_text"]
    )
    for el in candidates:
        if el.is_displayed() and len((el.text or "").strip()) <= 12:
            driver.execute_script("arguments[0].click()", el)
            return el.text
    return None


def run_signin_task(driver, cfg, task):
    """每日自动签到：新标签页打开福利页，未领取则点击领取，完成后关闭标签页。"""
    url = task["url"]
    log("任务[%s] 打开签到页：%s" % (task["id"], url))
    main_handle = driver.current_window_handle
    opened = False
    try:
        driver.switch_to.new_window("tab")
        opened = True
        driver.get(url)
        time.sleep(cfg["page_wait"])

        end = time.time() + cfg["signin_timeout"]
        card = None
        while time.time() < end:
            card = _find_signin_card(driver, cfg)
            if card is not None:
                break
            time.sleep(1)
        if card is None:
            log("任务[%s] 未找到“%s”卡片" % (task["id"], cfg["signin_score_text"]))
            return False

        text = (card.get_attribute("innerText") or card.text or "").strip()
        log("任务[%s] 签到卡片内容：%s" % (task["id"], text.replace("\n", " | ")))
        if cfg["signin_claimed_text"] in text:
            log("任务[%s] 今日已领取，直接返回" % task["id"])
            return True

        clicked = _click_signin(driver, card, cfg)
        if clicked is None:
            log("任务[%s] 未找到领取控件" % task["id"])
            return False
        log("任务[%s] 已点击领取：%s" % (task["id"], clicked))
        time.sleep(cfg["mask_wait"])

        card = _find_signin_card(driver, cfg)
        if card is not None and cfg["signin_claimed_text"] in (
            card.get_attribute("innerText") or ""
        ):
            log("任务[%s] 签到成功" % task["id"])
        else:
            log(
                "任务[%s] 已执行领取，未读取到“%s”，请人工确认"
                % (task["id"], cfg["signin_claimed_text"])
            )
        return True
    except WebDriverException as e:
        log("任务[%s] 签到异常: %s" % (task["id"], str(e).split("\n")[0]))
        return False
    finally:
        try:
            if opened and len(driver.window_handles) > 1:
                driver.close()
            driver.switch_to.window(main_handle)
            ensure_ready(driver, cfg)
        except WebDriverException as e:
            log("任务[%s] 关闭标签页异常: %s" % (task["id"], str(e).split("\n")[0]))


# 任务 id 与后台处理函数的对应关系，config.json 中的 id 必须是这里的键
TASK_HANDLERS = {
    "chat": run_chat_task,
    "daily_signin": run_signin_task,
}


def run_cron(driver, cfg, task):
    """按任务 id 分派到对应的处理函数。"""
    handler = TASK_HANDLERS.get(task["id"])
    if handler is None:
        log("未知任务 id: %s" % task["id"])
        return False
    return handler(driver, cfg, task)


# --------------------------------------------------------------------------
# 主循环
# --------------------------------------------------------------------------
class BrowserClosed(Exception):
    """浏览器被外部关闭或会话失效。"""


def ensure_browser(driver):
    """确认浏览器会话可用，被外部关闭时抛出 BrowserClosed。"""
    try:
        handles = driver.window_handles
    except Exception:
        # 浏览器被关闭后驱动连接也会断开，这里统一按会话失效处理
        raise BrowserClosed("浏览器会话已失效")
    if not handles:
        raise BrowserClosed("浏览器窗口已关闭")


def run(driver, cfg):
    log(f'open {cfg["homepage"]}')
    driver.get(cfg["homepage"])
    time.sleep(cfg["page_wait"])

    if apply_cookies(driver):
        driver.refresh()
        time.sleep(cfg["page_wait"])

    if not wait_app_ready(driver, cfg["app_ready_timeout"]):
        if not do_login(driver, cfg):
            raise RuntimeError("登录失败")
        save_cookies(driver)
    dismiss_mask(driver, cfg)

    log(
        "进入监控，状态检查间隔 %d 秒，任务数 %d"
        % (cfg["status_interval"], len(cfg["cron"]))
    )
    conn_wait = 0
    next_status = time.monotonic() + cfg["status_interval"]
    schedules = [{"task": task, "next": time.monotonic()} for task in cfg["cron"]]

    while True:
        # 浏览器可能被外部关闭，每轮先确认会话可用，异常则退出重新打开
        ensure_browser(driver)
        now = time.monotonic()

        # 6. 定期检查云电脑状态
        if now >= next_status:
            next_status = now + cfg["status_interval"]
            status = parse_status(driver)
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
                refresh_page(driver, cfg)

        # 5. 定时任务：各任务按自己的周期执行，仅“运行中”时执行，否则按状态检查间隔重试
        for item in schedules:
            if now < item["next"]:
                continue
            task = item["task"]
            status = parse_status(driver)
            if status and cfg["status_running"] in status:
                if not run_cron(driver, cfg, task):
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

        time.sleep(1)


def main():
    cfg = load_config()
    while True:
        driver = None
        try:
            driver = create_driver(cfg)
            run(driver, cfg)
        except KeyboardInterrupt:
            log("手动退出")
            break
        except BrowserClosed as e:
            log("%s，%d 秒后重新打开浏览器并登录" % (e, cfg["restart_delay"]))
            time.sleep(cfg["restart_delay"])
        except Exception as e:
            log("运行异常: %s，%d 秒后重启浏览器" % (str(e).split("\n")[0], cfg["restart_delay"]))
            log(traceback.format_exc().strip())
            time.sleep(cfg["restart_delay"])
        finally:
            if driver is not None:
                try:
                    driver.quit()
                except Exception:
                    pass
    return 0


if __name__ == "__main__":
    sys.exit(main())

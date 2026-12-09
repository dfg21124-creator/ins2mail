#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
ins2mail —— Instagram 关注账号更新 → RSSHub → 邮箱（GitHub Actions 版）

所有敏感信息走环境变量，仓库里不出现 cookie / 授权码。
本地调试时可以直接在命令行临时设置，或复制 .env.example 为 .env 后手动 export。

环境变量：
    RSSHUB_BASE    必填，RSSHub 地址，如 https://rsshub-ins.onrender.com
    RSSHUB_KEY     可选，RSSHub 的 ACCESS_KEY
    SMTP_USER      必填，发件邮箱，如 you@163.com
    SMTP_PASS      必填，163 客户端授权码（不是登录密码）
    MAIL_TO        可选，收件人，默认同 SMTP_USER
    ROUTE_MODE     可选，cookie | api | picuki，默认 cookie
    STATE_DIR      可选，状态目录，默认 <脚本目录>/state
    FEED_TIMEOUT   可选，单次抓取超时秒数，默认 120（免费容器冷启动要留足）
    SUMMARY_LIMIT  可选，正文截断长度，默认 300
    MAX_ITEMS      可选，单封邮件最多条数，默认 20

用法：
    python ins2mail.py              正常跑
    python ins2mail.py --dry-run    只打印，不发信不写状态
    python ins2mail.py --init       把当前所有内容记为已读，不发信
"""

from __future__ import annotations

import argparse
import calendar
import html as htmllib
import json
import logging
import os
import re
import smtplib
import sys
import time
from datetime import datetime, timedelta, timezone
from email.header import Header
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from email.utils import formataddr, formatdate, make_msgid
from typing import Dict, List, Optional, Set

import feedparser
import requests

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
MAX_KEEP = 200          # 每个账号保留多少条 guid 用于去重
TAG_RE = re.compile(r"<[^>]+>")
IMG_RE = re.compile(r'<img[^>]+src=["\']([^"\']+)["\']', re.I)

log = logging.getLogger("ins2mail")


# ---------------------------------------------------------------- 配置

def env(name: str, default: str = "") -> str:
    return (os.environ.get(name) or default).strip()


class Cfg:
    def __init__(self) -> None:
        self.rsshub = env("RSSHUB_BASE").rstrip("/")
        self.key = env("RSSHUB_KEY")
        self.smtp_host = env("SMTP_HOST", "smtp.163.com")
        self.smtp_port = int(env("SMTP_PORT", "465"))
        self.smtp_user = env("SMTP_USER")
        self.smtp_pass = env("SMTP_PASS").replace(" ", "")
        self.mail_to = env("MAIL_TO") or self.smtp_user
        self.mail_from_name = env("MAIL_FROM_NAME", "Instagram 更新")
        self.route_mode = env("ROUTE_MODE", "cookie")
        self.state_dir = env("STATE_DIR") or os.path.join(BASE_DIR, "state")
        self.feed_timeout = int(env("FEED_TIMEOUT", "120"))
        self.summary_limit = int(env("SUMMARY_LIMIT", "300"))
        self.max_items = int(env("MAX_ITEMS", "20"))
        # 连续失败多少轮才发失效告警，以及告警的去重冷却时间（小时）
        self.alert_after = int(env("ALERT_AFTER", "3"))
        self.alert_cooldown = int(env("ALERT_COOLDOWN_HOURS", "12"))
        self.tz = timezone(timedelta(hours=int(env("TZ_OFFSET", "8"))))


def load_accounts() -> List[str]:
    path = os.path.join(BASE_DIR, "accounts.txt")
    users: List[str] = []
    if os.path.exists(path):
        with open(path, encoding="utf-8") as f:
            for line in f:
                line = line.split("#", 1)[0].strip().lstrip("@")
                if line and line not in users:
                    users.append(line)
    extra = env("ACCOUNTS")
    for item in re.split(r"[,\s]+", extra):
        item = item.strip().lstrip("@")
        if item and item not in users:
            users.append(item)
    return users


# ---------------------------------------------------------------- 状态

def state_path(cfg: Cfg) -> str:
    return os.path.join(cfg.state_dir, "seen.json")


def load_state(cfg: Cfg) -> Dict:
    """状态：已见 guid、各账号连续失败计数、最近成功时间、上次告警时间。"""
    empty = {"feeds": {}, "failures": {}, "last_ok": {}, "last_alert": None}
    path = state_path(cfg)
    if not os.path.exists(path):
        return empty
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return empty
    if not isinstance(data, dict):
        return empty
    feeds = data.get("feeds") or {}
    failures = data.get("failures") or {}
    last_ok = data.get("last_ok") or {}
    return {
        "feeds": {k: list(v) for k, v in feeds.items() if isinstance(v, list)},
        "failures": {k: dict(v) for k, v in failures.items() if isinstance(v, dict)},
        "last_ok": {k: v for k, v in last_ok.items() if isinstance(v, str)},
        "last_alert": data.get("last_alert") if isinstance(data.get("last_alert"), str) else None,
    }


def save_state(cfg: Cfg, state: Dict, old: Dict) -> bool:
    """只在内容变化时落盘，返回是否写入。"""
    if state == old:
        return False
    os.makedirs(cfg.state_dir, exist_ok=True)
    path = state_path(cfg)
    tmp = path + ".tmp"
    payload = {
        "version": 2,
        "updated": datetime.now(cfg.tz).isoformat(timespec="seconds"),
        "feeds": state["feeds"],
        "failures": state["failures"],
        "last_ok": state["last_ok"],
        "last_alert": state["last_alert"],
    }
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=1, sort_keys=True)
        f.write("\n")
    os.replace(tmp, path)
    return True


# ---------------------------------------------------------------- 抓取

def feed_url(cfg: Cfg, user: str) -> str:
    if cfg.route_mode == "cookie":
        # 现行 RSSHub 只有一个 Instagram 用户路由，必须配 INSTAGRAM_COOKIE
        url = f"{cfg.rsshub}/instagram/user/{user}"
    elif cfg.route_mode == "picuki":
        url = f"{cfg.rsshub}/picuki/profile/{user}/1"
    else:
        raise ValueError(f"未知 ROUTE_MODE: {cfg.route_mode}")
    if cfg.key:
        url += ("&" if "?" in url else "?") + "key=" + cfg.key
    return url


def plain(text: str, limit: int) -> str:
    text = htmllib.unescape(TAG_RE.sub(" ", text or ""))
    text = re.sub(r"\s+", " ", text).strip()
    return text[:limit].rstrip() + "…" if len(text) > limit else text


def first_image(entry) -> str:
    m = IMG_RE.search(entry.get("summary", "") or "")
    if m:
        return m.group(1)
    media = entry.get("media_content") or []
    if media and isinstance(media, list):
        return media[0].get("url", "")
    return ""


def entry_time(entry, tz) -> str:
    for key in ("published_parsed", "updated_parsed"):
        t = entry.get(key)
        if t:
            return datetime.fromtimestamp(calendar.timegm(t), tz).strftime("%m-%d %H:%M")
    return datetime.now(tz).strftime("%m-%d %H:%M")


class PermanentError(RuntimeError):
    """重试也没用的错误：账号不存在、KEY 不对。"""


def fetch_feed(cfg: Cfg, user: str) -> List[Dict]:
    url = feed_url(cfg, user)
    last_err: Optional[Exception] = None
    for attempt in range(1, 3):
        try:
            resp = requests.get(
                url,
                timeout=cfg.feed_timeout,
                headers={"User-Agent": "Mozilla/5.0 (compatible; ins2mail/2.0)"},
            )
            if resp.status_code == 401:
                raise PermanentError("401 鉴权失败：RSSHUB_KEY 不对或没传")
            if resp.status_code == 404:
                raise PermanentError("404 路由不存在：用户名拼错，或 RSSHub 版本不支持该路由")
            if resp.status_code == 503 and b"INSTAGRAM_COOKIE" in resp.content:
                raise PermanentError(
                    "RSSHub 缺少 INSTAGRAM_COOKIE：Instagram 路由必须带登录 cookie，"
                    "去仓库 Secrets 加一个 INSTAGRAM_COOKIE"
                )
            if resp.status_code != 200:
                raise RuntimeError(f"HTTP {resp.status_code}")
            parsed = feedparser.parse(resp.content)
            if not parsed.entries:
                raise RuntimeError("feed 为空（cookie 失效或被限流），也可能是容器正在冷启动")
            items = []
            for e in parsed.entries:
                guid = e.get("id") or e.get("link") or ""
                if not guid:
                    continue
                items.append(
                    {
                        "guid": guid,
                        "user": user,
                        "link": e.get("link", ""),
                        "summary": plain(e.get("summary", ""), cfg.summary_limit),
                        "img": first_image(e),
                        "time": entry_time(e, cfg.tz),
                    }
                )
            return items
        except PermanentError:
            raise
        except Exception as exc:  # noqa: BLE001
            last_err = exc
            if attempt < 2:
                log.info("[%s] 第 %d 次抓取失败（%s），15 秒后重试", user, attempt, exc)
                time.sleep(15)
    raise RuntimeError(str(last_err))


# ---------------------------------------------------------------- 邮件

def build_html(cfg: Cfg, items: List[Dict], failed: List[str]) -> str:
    blocks = []
    for it in items:
        img = (
            f'<div style="margin:12px 0 0"><img src="{it["img"]}" '
            f'style="max-width:520px;width:100%;border-radius:8px" /></div>'
            if it["img"]
            else ""
        )
        blocks.append(
            f"""<table width="100%" cellpadding="0" cellspacing="0" style="border:1px solid #e6e6e6;border-radius:10px;margin:0 0 16px">
  <tr><td style="padding:14px 16px 0;font-size:15px;font-weight:600;color:#111">@{it['user']}</td></tr>
  <tr><td style="padding:4px 16px 0;font-size:12px;color:#999">{it['time']}</td></tr>
  <tr><td style="padding:10px 16px 0;font-size:14px;line-height:1.75;color:#333">{htmllib.escape(it['summary'])}</td></tr>
  <tr><td style="padding:0 16px">{img}</td></tr>
  <tr><td style="padding:12px 16px 16px">
    <a href="{it['link']}" style="display:inline-block;padding:7px 16px;background:#0095f6;color:#ffffff;border-radius:6px;text-decoration:none;font-size:13px">查看原帖</a>
  </td></tr>
</table>"""
        )

    warn = ""
    if failed:
        warn = (
            '<div style="margin:0 0 16px;padding:10px 14px;background:#fff7e6;'
            'border:1px solid #ffe0a3;border-radius:8px;font-size:13px;color:#8a5a00">'
            f"本次抓取失败：{htmllib.escape('、'.join(failed))}（多半是 cookie 过期或容器在冷启动）</div>"
        )

    return f"""<!DOCTYPE html>
<html><head><meta charset="utf-8"></head>
<body style="margin:0;padding:20px;background:#f5f5f5;font-family:-apple-system,BlinkMacSystemFont,'Segoe UI','Microsoft YaHei',sans-serif">
<div style="max-width:600px;margin:0 auto">
  <div style="font-size:16px;font-weight:600;color:#111;margin:0 0 14px">Instagram 关注更新 · {len(items)} 条</div>
  {warn}
  {''.join(blocks)}
  <div style="font-size:12px;color:#aaa;text-align:center;padding:8px 0 0">由 RSSHub + ins2mail 自动发送</div>
</div>
</body></html>"""


def build_alert_html(cfg: Cfg, users: List[str], failures: Dict[str, Dict], last_ok: Dict[str, str]) -> str:
    """cookie 失效 / 连续抓取失败时发的告警邮件。"""
    rows = []
    for user in users:
        rec = failures.get(user) or {}
        since = str(rec.get("since") or "")[:16].replace("T", " ")
        ok = last_ok.get(user)
        if ok:
            try:
                ok = datetime.fromisoformat(ok).strftime("%m-%d %H:%M")
            except ValueError:
                pass
        else:
            ok = "本次运行内无成功记录"
        rows.append(
            '<div style="margin:0 0 14px;padding:12px 14px;background:#fff;border:1px solid #eee;border-radius:8px">'
            f'<div style="font-size:14px;font-weight:600;color:#111;margin:0 0 6px">@{htmllib.escape(user)} '
            f'连续失败 {rec.get("count", 0)} 次</div>'
            f'<div style="font-size:13px;color:#666;line-height:1.7">'
            f"起始：{htmllib.escape(since)}<br>"
            f"最近成功：{htmllib.escape(ok)}<br>"
            f'<span style="color:#b04a00">最近错误：{htmllib.escape(str(rec.get("last_error") or "未知"))}</span>'
            "</div></div>"
        )
    return f"""<!DOCTYPE html>
<html><head><meta charset="utf-8"></head>
<body style="margin:0;padding:20px;background:#f5f5f5;font-family:-apple-system,BlinkMacSystemFont,'Segoe UI','Microsoft YaHei',sans-serif">
<div style="max-width:600px;margin:0 auto">
  <div style="font-size:16px;font-weight:600;color:#b00020;margin:0 0 12px">Instagram 抓取连续失败，cookie 可能已失效</div>
  <div style="font-size:13px;color:#555;line-height:1.8;margin:0 0 14px">
    这些账号已经连续 {cfg.alert_after} 轮以上抓不到内容，最常见的原因是 Instagram 登录 cookie 过期。
    按下面三步修一次就好，修好前不会再收到新帖推送。
  </div>
  {''.join(rows)}
  <div style="font-size:13px;color:#333;line-height:1.9;margin:16px 0 0">
    <b>怎么修</b><br>
    1. 用能上 Instagram 的浏览器打开 instagram.com 并确认已登录；<br>
    2. F12 → Application/存储 → Cookies → https://www.instagram.com，复制 <code>sessionid</code> 和 <code>ds_user_id</code>；<br>
    3. 仓库 Settings → Secrets and variables → Actions → 更新 <code>INSTAGRAM_COOKIE</code>
    （格式 <code>sessionid=...; ds_user_id=...</code>），再手动跑一次 workflow 确认。
  </div>
  <div style="font-size:12px;color:#aaa;text-align:center;padding:14px 0 0">
    本轮告警 {cfg.alert_cooldown} 小时内不重复发送 · 由 ins2mail 自动发出
  </div>
</div>
</body></html>"""


def send_mail(cfg: Cfg, subject: str, html: str) -> None:
    msg = MIMEMultipart("alternative")
    msg["Subject"] = Header(subject, "utf-8")
    msg["From"] = formataddr((str(Header(cfg.mail_from_name, "utf-8")), cfg.smtp_user))
    msg["To"] = cfg.mail_to
    msg["Date"] = formatdate(localtime=True)
    msg["Message-ID"] = make_msgid(domain="163.com")
    msg.attach(MIMEText(html, "html", "utf-8"))

    with smtplib.SMTP_SSL(cfg.smtp_host, cfg.smtp_port, timeout=40) as s:
        s.login(cfg.smtp_user, cfg.smtp_pass)
        s.sendmail(cfg.smtp_user, [cfg.mail_to], msg.as_string())


# ---------------------------------------------------------------- 主流程

def run(args) -> int:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
        datefmt="%H:%M:%S",
    )
    cfg = Cfg()

    if args.test_mail:
        # 只验证 163 通道：不抓 Instagram，也不动状态文件
        try:
            send_mail(
                cfg,
                f"ins2mail 通道测试 · {datetime.now(cfg.tz):%m-%d %H:%M}",
                "<p>如果你收到这封邮件，说明 163 授权码和收件地址都配对了。</p>"
                "<p>接下来把 workflow 里的命令改回 <code>python ins2mail.py</code> 即可。</p>",
            )
        except Exception as exc:  # noqa: BLE001
            log.error("测试邮件发送失败：%s", exc)
            return 3
        log.info("测试邮件已发送到 %s", cfg.mail_to)
        return 0

    if not cfg.rsshub:
        log.error("缺少 RSSHUB_BASE，请先配置")
        return 2
    accounts = load_accounts()
    if not accounts:
        log.error("accounts.txt 是空的，先填几个 Instagram 用户名")
        return 2
    if not args.dry_run and (not cfg.smtp_user or not cfg.smtp_pass):
        log.error("缺少 SMTP_USER / SMTP_PASS")
        return 2

    old_state = load_state(cfg)
    feeds: Dict[str, List[str]] = {k: list(v) for k, v in old_state["feeds"].items()}
    failures: Dict[str, Dict] = {k: dict(v) for k, v in old_state["failures"].items()}
    last_ok: Dict[str, str] = dict(old_state["last_ok"])
    last_alert = old_state["last_alert"]
    now = datetime.now(cfg.tz)

    pending: List[Dict] = []
    failed: List[str] = []

    for user in accounts:
        try:
            items = fetch_feed(cfg, user)
        except Exception as exc:  # noqa: BLE001
            log.warning("[%s] 抓取失败：%s", user, exc)
            failed.append(user)
            rec = failures.get(user) or {"count": 0, "since": None}
            rec["count"] = int(rec.get("count") or 0) + 1
            rec["since"] = rec.get("since") or now.isoformat(timespec="seconds")
            rec["last_error"] = str(exc)[:160]
            failures[user] = rec
            continue

        # 抓到了就清零失败计数
        failures.pop(user, None)
        last_ok[user] = now.isoformat(timespec="seconds")

        known = feeds.get(user)
        guids = [it["guid"] for it in items]

        if known is None or args.init:
            # 首次订阅这个账号：只建索引，不倒灌历史
            feeds[user] = guids[:MAX_KEEP]
            log.info("[%s] 首次收录，索引 %d 条（不发信）", user, len(guids))
            continue

        known_set: Set[str] = set(known)
        new_items = [it for it in items if it["guid"] not in known_set]
        merged = guids + [g for g in known if g not in set(guids)]
        feeds[user] = merged[:MAX_KEEP]
        log.info("[%s] feed %d 条，新增 %d 条", user, len(guids), len(new_items))
        pending.extend(new_items)

    if args.dry_run:
        for it in pending:
            print(f"@{it['user']} {it['time']} {it['link']}")
            print(f"  {it['summary']}")
        print(f"[dry-run] 待发 {len(pending)} 条，失败 {len(failed)} 个账号，无写入")
        return 0

    # ---- cookie 失效告警：连续失败到阈值，且不在冷却期，就发一封
    due = sorted(u for u in failed if int((failures.get(u) or {}).get("count") or 0) >= cfg.alert_after)
    cooling = False
    if last_alert:
        try:
            cooling = (now - datetime.fromisoformat(last_alert)) < timedelta(hours=cfg.alert_cooldown)
        except ValueError:
            cooling = False

    if due and not cooling:
        try:
            send_mail(
                cfg,
                f"【ins2mail 告警】Instagram 抓取连续失败 · {now:%m-%d %H:%M}",
                build_alert_html(cfg, due, failures, last_ok),
            )
            last_alert = now.isoformat(timespec="seconds")
            log.warning("已发送 cookie 失效告警：%s", "、".join(due))
        except Exception as exc:  # noqa: BLE001
            log.error("告警邮件发送失败：%s", exc)
    elif due:
        log.warning("需要告警但处于冷却期（上次 %s），本轮不发", last_alert)

    changed = save_state(
        cfg,
        {"feeds": feeds, "failures": failures, "last_ok": last_ok, "last_alert": last_alert},
        old_state,
    )
    log.info("状态文件%s", "已更新" if changed else "无变化")

    if failed and not pending and len(failed) == len(accounts):
        log.error("所有账号都抓取失败，检查 RSSHub 是否在线 / cookie 是否过期")
        return 1

    if not pending:
        log.info("没有新内容")
        return 0

    chunk = max(1, cfg.max_items)
    groups = [pending[i : i + chunk] for i in range(0, len(pending), chunk)]
    for idx, group in enumerate(groups, 1):
        subject = f"Instagram 更新 {len(pending)} 条 · {datetime.now(cfg.tz):%m-%d %H:%M}"
        if len(groups) > 1:
            subject += f"（{idx}/{len(groups)}）"
        try:
            send_mail(cfg, subject, build_html(cfg, group, failed))
            log.info("已发送：%s（%d 条）", subject, len(group))
        except Exception as exc:  # noqa: BLE001
            log.error("发信失败：%s", exc)
            return 3

    return 0


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true", help="只打印，不发信不写状态")
    ap.add_argument("--init", action="store_true", help="把当前内容全部记为已读")
    ap.add_argument("--test-mail", action="store_true", help="只发一封测试邮件，验证 163 通道")
    return run(ap.parse_args())


if __name__ == "__main__":
    sys.exit(main())
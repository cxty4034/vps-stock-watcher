#!/usr/bin/env python3
"""
vps-stock-watcher: 美西电信优化线路 VPS 补货监控脚本

监控源：
1. VMISS 官方 Telegram 频道 (https://t.me/s/vmiss_com)
2. DMIT 官方 Telegram 频道 (https://t.me/s/dmitnews)
3. 搬瓦工补货 Telegram 频道 (https://t.me/s/BandwagonHostNews)
4. 搬瓦工实时库存页 (https://stock.bwg.net)
5. VMISS 洛杉矶商店页直探 (容错模块，遇 403/503/Cloudflare 自动跳过)
6. HostDare 洛杉矶 CN2 GIA 商店页直探 (仅 CSSD1 / CAMD1，容错模块)
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import re
import sys
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib.parse import quote, urljoin, urlparse

import requests
from bs4 import BeautifulSoup
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

# 北京时间 (UTC+8)
CST = timezone(timedelta(hours=8))

DEFAULT_TIMEOUT = 15
DEFAULT_STATE_PATH = Path(__file__).resolve().parent / "state.json"

BROWSER_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
}

CLOUDFLARE_SIGNATURES = (
    "just a moment...",
    "cf-browser-verification",
    "cdn-cgi/challenge-platform",
    "attention required! | cloudflare",
    "checking your browser",
    "cf_chl_opt",
)

logging.basicConfig(
    level=logging.INFO,
    format="[%(asctime)s] [%(levelname)s] %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
logger = logging.getLogger("vps-stock-watcher")


@dataclass
class AlertItem:
    vendor: str
    summary: str
    message: str
    pub_time: str
    promo_hint: str
    buy_url: str
    custom_body: str | None = None


@dataclass
class TelegramChannelRule:
    channel: str
    vendor: str
    positive_group_a: tuple[str, ...]
    positive_group_b: tuple[str, ...]
    exclude_keywords: tuple[str, ...]
    # 若非空：仅当命中排除词且「不含」任一豁免词时排除（用于 VMISS）
    exclude_exempt_if_contains: tuple[str, ...]
    default_buy_url: str
    preferred_domains: tuple[str, ...]
    promo_hint: str


TELEGRAM_RULES: tuple[TelegramChannelRule, ...] = (
    TelegramChannelRule(
        channel="vmiss_com",
        vendor="VMISS",
        positive_group_a=("CN2", "TRI", "9929", "洛杉矶", "US.LA"),
        positive_group_b=("Basic", "补货", "restock", "上线", "优惠", "活动", "OFF"),
        exclude_keywords=("维护", "Migration", "香港", "HK", "日本", "JP", "韩国", "KR"),
        exclude_exempt_if_contains=("US.LA", "洛杉矶"),
        default_buy_url="https://app.vmiss.com/store",
        preferred_domains=("app.vmiss.com", "vmiss.com"),
        promo_hint="常见循环优惠码：20%OFF / 30%OFF（以公告原文为准）",
    ),
    TelegramChannelRule(
        channel="dmitnews",
        vendor="DMIT",
        positive_group_a=("LAX.Pro", "MALIBU", "LAX.EB", "CN2"),
        positive_group_b=("补货", "restock", "WEE", "活动", "购买", "act.dmithost.net", "上架"),
        exclude_keywords=("LAX.T1", "HKG", "TYO", "Echo", "维护", "故障", "补偿"),
        exclude_exempt_if_contains=(),
        default_buy_url="https://www.dmit.io/cart.php",
        preferred_domains=("act.dmithost.net", "www.dmit.io", "dmit.io"),
        promo_hint="DMIT 热门特价款通常无通用优惠码，直购即可（若有活动码见原文）",
    ),
    TelegramChannelRule(
        channel="BandwagonHostNews",
        vendor="搬瓦工",
        positive_group_a=("DC1", "DC6", "DC9", "BIGGERBOX", "MEGABOX", "CN2 GIA", "限量"),
        positive_group_b=("补货", "有货", "上架", "restock", "购买"),
        exclude_keywords=("MINICHICKEN", "荷兰", "阿姆斯特丹", "日本", "大阪", "香港", "迪拜"),
        exclude_exempt_if_contains=(),
        default_buy_url="https://stock.bwg.net",
        preferred_domains=("bwh81.net", "bwh88.net", "bwh89.net", "bandwagonhost.com", "stock.bwg.net"),
        promo_hint="常规优惠码参考：BWHCGLUKKB（约 6.77% 折扣，以结账页为准）",
    ),
)

VMISS_STORE_TARGETS: tuple[tuple[str, str], ...] = (
    ("US.LA.CN2", "https://app.vmiss.com/store/us-los-angeles-cn2"),
    ("US.LA.TRI", "https://app.vmiss.com/store/us-los-angeles-tri"),
    ("US.LA.9929", "https://app.vmiss.com/store/us-los-angeles-9929"),
)

HOSTDARE_STORE_TARGETS: tuple[tuple[str, str], ...] = (
    ("CSSD1", "https://bill.hostdare.com/store/premium-china-optimized-nvme-kvm"),
    ("CAMD1", "https://bill.hostdare.com/store/premium-china-optimized-amd-kvm-vps-usa"),
)
HOSTDARE_PROMO_TIP = (
    "先晚高峰 ping 185.186.146.8 测丢包；"
    "结账可试码 DEAL25 / VU6E1H58UY / XW4JNQQJ8L / W3VMAXF40N，"
    "支付宝付款，系统选 Debian 12"
)

BWG_STOCK_PAGE_URL = "https://stock.bwg.net"
BWG_STOCK_API_URL = "https://stock.bwg.net/api/products"
BWG_MAX_ANNUAL_PRICE = 60.0
BWG_POSITIVE_A = ("BIGGERBOX", "MEGABOX", "CN2 GIA")
BWG_POSITIVE_B = ("限量", "Limited", "DC1", "DC6", "DC9")
BWG_EXCLUDE = ("MINICHICKEN", "荷兰", "阿姆斯特丹", "日本", "大阪", "东京", "香港", "新加坡", "迪拜")


# ---------- 基础工具函数 ----------


def build_session(with_retry: bool = True) -> requests.Session:
    """构造带常规浏览器请求头的 requests Session。"""
    session = requests.Session()
    session.headers.update(BROWSER_HEADERS)
    if with_retry:
        retry = Retry(
            total=2,
            backoff_factor=1.0,
            status_forcelist=(500, 502, 504),
            allowed_methods=("GET", "POST"),
            raise_on_status=False,
        )
        adapter = HTTPAdapter(max_retries=retry)
        session.mount("https://", adapter)
        session.mount("http://", adapter)
    return session


def now_cst_str() -> str:
    return datetime.now(CST).strftime("%Y-%m-%d %H:%M:%S +08:00")


def format_iso_to_cst(iso_str: str) -> str:
    if not iso_str:
        return now_cst_str()
    try:
        dt = datetime.fromisoformat(iso_str.replace("Z", "+00:00"))
        return dt.astimezone(CST).strftime("%Y-%m-%d %H:%M:%S +08:00")
    except ValueError:
        return iso_str


def mask_url_secret(url: str) -> str:
    """脱敏打印 Bark URL，避免在 CI 日志中暴露 Key。"""
    try:
        parsed = urlparse(url)
        return f"{parsed.scheme}://{parsed.netloc}/***"
    except Exception:
        return "***"


def keyword_match(text: str, keyword: str) -> bool:
    """
    不区分大小写的智能关键词匹配：
    - 纯 ASCII 字母短词（如 OFF/HK/JP/KR/TRI/WEE/Basic/Echo/HKG/TYO）增加字母边界，
      避免误匹配 official/week/between 等普通英文单词，同时兼容 20%OFF、US.LA.TRI、香港HK。
    - 带数字的代号（如 DC1/DC6/DC9/9929）增加字母数字边界，避免 DC1 误匹配 DC10。
    - restock/migration 及中文词使用常规子串匹配（兼容 restocked 等变体）。
    """
    kw = keyword.strip()
    if not kw:
        return False
    lower_kw = kw.lower()

    if lower_kw in ("restock", "migration"):
        return lower_kw in text.lower()

    if re.fullmatch(r"[A-Za-z]+", kw):
        pattern = rf"(?<![A-Za-z]){re.escape(kw)}(?![A-Za-z])"
        return re.search(pattern, text, flags=re.IGNORECASE) is not None

    if re.fullmatch(r"[A-Za-z0-9._-]+", kw):
        pattern = rf"(?<![A-Za-z0-9]){re.escape(kw)}(?![A-Za-z0-9])"
        return re.search(pattern, text, flags=re.IGNORECASE) is not None

    return lower_kw in text.lower()


def matched_keywords(text: str, keywords: tuple[str, ...]) -> list[str]:
    return [kw for kw in keywords if keyword_match(text, kw)]


def parse_post_number(post_id: str | None) -> int:
    if not post_id or "/" not in post_id:
        return 0
    tail = post_id.rsplit("/", 1)[-1]
    return int(tail) if tail.isdigit() else 0


def clean_snippet(text: str, limit: int = 150) -> str:
    compact = re.sub(r"[ \t]+", " ", text)
    compact = re.sub(r"\n{2,}", "\n", compact).strip()
    if len(compact) <= limit:
        return compact
    return compact[:limit].rstrip() + "…"


def extract_promo_code_from_text(text: str) -> str | None:
    """尽量从正文提取优惠码字段，提取不到则返回 None。"""
    patterns = (
        r"(?:优惠码|折扣码|promo\s*code|coupon(?:\s*code)?)\s*[:：]?\s*([A-Za-z0-9_%-]{4,32})",
        r"\b(\d{1,2}%OFF)\b",
    )
    for pat in patterns:
        m = re.search(pat, text, flags=re.IGNORECASE)
        if m:
            return m.group(1)
    return None


def infer_vmiss_buy_url(text: str, fallback: str) -> str:
    if keyword_match(text, "9929"):
        return "https://app.vmiss.com/store/us-los-angeles-9929"
    if keyword_match(text, "TRI"):
        return "https://app.vmiss.com/store/us-los-angeles-tri"
    if keyword_match(text, "CN2"):
        return "https://app.vmiss.com/store/us-los-angeles-cn2"
    return fallback


# ---------- 推送模块 ----------


def send_bark_notification(
    session: requests.Session,
    bark_url: str,
    alert: AlertItem,
    dry_run: bool = False,
) -> bool:
    """发送 Bark iPhone 推送通知，优先 JSON POST，必要时回退 GET。"""
    title = f"【VPS补货】{alert.vendor} - {alert.summary}"
    if alert.custom_body:
        body = alert.custom_body
    else:
        body_lines = [
            clean_snippet(alert.message, limit=150),
            f"发布时间：{alert.pub_time}",
            f"优惠码提示：{alert.promo_hint}",
        ]
        body = "\n".join(body_lines)

    if dry_run:
        logger.info("[DRY-RUN] 推送预览 -> 标题: %s | 链接: %s\n%s", title, alert.buy_url, body)
        return True

    if not bark_url:
        logger.error("环境变量 BARK_URL 未配置，无法发送推送：%s", title)
        return False

    endpoint = bark_url.rstrip("/")
    payload = {
        "title": title,
        "body": body,
        "level": "timeSensitive",
        "url": alert.buy_url,
        "group": "VPS补货",
    }

    try:
        resp = session.post(endpoint, json=payload, timeout=DEFAULT_TIMEOUT)
        if resp.status_code == 200:
            logger.info("Bark 推送成功 (%s): %s", mask_url_secret(endpoint), title)
            return True

        # 兼容仅支持 GET 路径参数的旧版自建 Bark 服务端
        if resp.status_code in (404, 405):
            get_url = f"{endpoint}/{quote(title, safe='')}/{quote(body, safe='')}"
            resp_get = session.get(
                get_url,
                params={
                    "level": "timeSensitive",
                    "url": alert.buy_url,
                    "group": "VPS补货",
                },
                timeout=DEFAULT_TIMEOUT,
            )
            if resp_get.status_code == 200:
                logger.info("Bark GET 回退推送成功 (%s): %s", mask_url_secret(endpoint), title)
                return True
            logger.error("Bark GET 推送失败: HTTP %s - %s", resp_get.status_code, resp_get.text[:200])
            return False

        logger.error("Bark POST 推送失败: HTTP %s - %s", resp.status_code, resp.text[:200])
        return False
    except requests.RequestException as exc:
        logger.error("Bark 推送网络异常: %s", exc)
        return False


# ---------- 源 1-3：Telegram 官方频道监控 ----------


def evaluate_telegram_message(rule: TelegramChannelRule, text: str) -> tuple[bool, list[str]]:
    """按频道规则判断消息是否命中补货条件，返回 (是否命中, 命中的正向词列表)。"""
    if not text.strip():
        return False, []

    hits_a = matched_keywords(text, rule.positive_group_a)
    if not hits_a:
        return False, []

    hits_b = matched_keywords(text, rule.positive_group_b)
    if not hits_b:
        return False, []

    hits_ex = matched_keywords(text, rule.exclude_keywords)
    if hits_ex:
        if rule.exclude_exempt_if_contains:
            # VMISS 规则：仅当含排除词且不含 US.LA / 洛杉矶 时排除
            if not matched_keywords(text, rule.exclude_exempt_if_contains):
                return False, []
        else:
            # 严格排除（DMIT / 搬瓦工）
            return False, []

    return True, hits_a + hits_b


def pick_purchase_url(rule: TelegramChannelRule, text: str, links: list[str], post_id: str) -> str:
    """优先提取正文中商家直达链接，否则按规则回退。"""
    for href in links:
        lower = href.lower()
        if any(domain in lower for domain in rule.preferred_domains):
            return href
    if rule.channel == "vmiss_com":
        return infer_vmiss_buy_url(text, rule.default_buy_url)
    for href in links:
        if href.startswith(("http://", "https://")) and "t.me/" not in href.lower():
            return href
    return rule.default_buy_url or f"https://t.me/{post_id}"


def fetch_telegram_messages(session: requests.Session, channel: str) -> list[dict[str, Any]]:
    url = f"https://t.me/s/{channel}"
    resp = session.get(url, timeout=DEFAULT_TIMEOUT)
    resp.raise_for_status()

    soup = BeautifulSoup(resp.text, "lxml")
    messages: list[dict[str, Any]] = []

    for node in soup.select(".tgme_widget_message"):
        post_id = (node.get("data-post") or "").strip()
        post_num = parse_post_number(post_id)
        if not post_id or post_num <= 0:
            continue

        time_el = node.select_one("time")
        pub_time = format_iso_to_cst(time_el.get("datetime", "") if time_el else "")

        text_el = node.select_one(".tgme_widget_message_text")
        text = text_el.get_text("\n", strip=True) if text_el else ""
        links = [
            a.get("href", "").strip()
            for a in (text_el.select("a[href]") if text_el else [])
            if a.get("href")
        ]

        messages.append(
            {
                "post_id": post_id,
                "post_num": post_num,
                "pub_time": pub_time,
                "text": text,
                "links": links,
            }
        )

    messages.sort(key=lambda item: item["post_num"])
    return messages


def check_telegram_channels(
    session: requests.Session,
    state: dict[str, Any],
    is_cold_start: bool,
    bark_url: str,
    dry_run: bool,
) -> bool:
    """检查 3 个 Telegram 频道，返回状态是否有变更。"""
    tg_state: dict[str, str] = state.setdefault("telegram", {})
    changed = False

    for rule in TELEGRAM_RULES:
        try:
            messages = fetch_telegram_messages(session, rule.channel)
        except Exception as exc:
            logger.warning("抓取 Telegram 频道 @%s 失败，已跳过：%s", rule.channel, exc)
            continue

        if not messages:
            logger.warning("Telegram 频道 @%s 未解析到消息节点", rule.channel)
            continue

        latest_msg = messages[-1]
        prev_post_id = tg_state.get(rule.channel)
        prev_num = parse_post_number(prev_post_id)

        if is_cold_start or not prev_post_id:
            tg_state[rule.channel] = latest_msg["post_id"]
            changed = True
            logger.info(
                "[冷启动基线] @%s 已记录最新消息 %s（共 %d 条历史消息未触发推送）",
                rule.channel,
                latest_msg["post_id"],
                len(messages),
            )
            continue

        new_messages = [m for m in messages if m["post_num"] > prev_num]
        if not new_messages:
            logger.info("@%s 无新消息（最新 %s）", rule.channel, prev_post_id)
            continue

        logger.info("@%s 发现 %d 条新消息（自 %s 之后）", rule.channel, len(new_messages), prev_post_id)

        for msg in new_messages:
            matched, hits = evaluate_telegram_message(rule, msg["text"])
            if matched:
                summary = " / ".join(dict.fromkeys(hits[:3]))
                detected_code = extract_promo_code_from_text(msg["text"])
                promo_hint = f"原文识别到：{detected_code}；{rule.promo_hint}" if detected_code else rule.promo_hint
                buy_url = pick_purchase_url(rule, msg["text"], msg["links"], msg["post_id"])
                alert = AlertItem(
                    vendor=rule.vendor,
                    summary=summary,
                    message=msg["text"],
                    pub_time=msg["pub_time"],
                    promo_hint=promo_hint,
                    buy_url=buy_url,
                )
                ok = send_bark_notification(session, bark_url, alert, dry_run=dry_run)
                if not ok:
                    logger.warning(
                        "@%s 消息 %s 推送未成功，暂不推进游标，留待下次重试",
                        rule.channel,
                        msg["post_id"],
                    )
                    break

            # 仅在未触发推送或推送成功后推进游标
            if tg_state.get(rule.channel) != msg["post_id"]:
                tg_state[rule.channel] = msg["post_id"]
                changed = True

    return changed


# ---------- 源 4：搬瓦工实时库存页 (stock.bwg.net) ----------


def is_target_bwg_plan(name: str, datacenter: str, price: float, categories: list[str] | None = None) -> bool:
    """判断搬瓦工套餐是否为目标美西低价限量 CN2 GIA / Box 套餐。"""
    if price <= 0 or price > BWG_MAX_ANNUAL_PRICE:
        return False

    cat_text = " ".join(categories or [])
    combined = f"{name} {datacenter} {cat_text}"

    # 排除词仅针对套餐名称判断，避免 CN2 GIA-E 这类「美西主推但附带可选日本/荷兰机房」的限量套餐被误杀
    if matched_keywords(name, BWG_EXCLUDE):
        return False
    if not matched_keywords(combined, BWG_POSITIVE_A):
        return False
    if not matched_keywords(combined, BWG_POSITIVE_B):
        return False
    return True


def fetch_bwg_stock_plans(session: requests.Session) -> list[dict[str, Any]]:
    """
    获取搬瓦工实时库存列表：
    优先请求 stock.bwg.net 前端使用的 /api/products JSON 接口；
    若接口结构变化或不可用，自动回退解析 stock.bwg.net 静态 HTML 表格。
    """
    try:
        resp = session.get(BWG_STOCK_API_URL, timeout=DEFAULT_TIMEOUT)
        if resp.status_code == 200:
            raw_list = resp.json()
            if isinstance(raw_list, list) and raw_list:
                plans: list[dict[str, Any]] = []
                for p in raw_list:
                    try:
                        price = float(p.get("price", 0))
                    except (TypeError, ValueError):
                        continue
                    pid = str(p.get("pid", "")).strip()
                    name = str(p.get("circuit_type", "")).strip()
                    datacenter = str(p.get("datacenter", "")).strip()
                    categories = p.get("category") if isinstance(p.get("category"), list) else []
                    if not pid or not name:
                        continue
                    in_stock = str(p.get("status")) == "1"
                    plans.append(
                        {
                            "id": pid,
                            "name": name,
                            "datacenter": datacenter,
                            "categories": categories,
                            "price": price,
                            "cpu": str(p.get("cpu", "")),
                            "memory": str(p.get("memory", "")),
                            "ssd": str(p.get("ssd", "")),
                            "band": str(p.get("band", "")),
                            "bandwidth": str(p.get("bandwidth", "")),
                            "in_stock": in_stock,
                            "buy_url": f"{BWG_STOCK_PAGE_URL}/{pid}",
                        }
                    )
                return plans
    except Exception as exc:
        logger.warning("搬瓦工库存 API 请求异常，尝试回退解析网页 HTML：%s", exc)

    # 回退方案：直接解析 HTML 表格
    resp = session.get(BWG_STOCK_PAGE_URL, timeout=DEFAULT_TIMEOUT)
    resp.raise_for_status()
    soup = BeautifulSoup(resp.text, "lxml")
    plans = []
    for row in soup.select("table tbody tr"):
        cols = [td.get_text(" ", strip=True) for td in row.select("td")]
        if len(cols) < 3:
            continue
        row_text = " ".join(cols)
        price_match = re.search(r"\$\s*(\d+(?:\.\d+)?)", row_text)
        if not price_match:
            continue
        price = float(price_match.group(1))
        name = cols[0]
        lower_row = row_text.lower()
        out_of_stock = ("缺货" in row_text) or ("out of stock" in lower_row)
        in_stock = (not out_of_stock) and any(
            token in lower_row for token in ("有货", "in stock", "立即购买", "购买")
        )
        link_el = row.select_one("a[href]")
        buy_url = urljoin(BWG_STOCK_PAGE_URL, link_el["href"]) if link_el else BWG_STOCK_PAGE_URL
        plans.append(
            {
                "id": re.sub(r"\s+", "_", name),
                "name": name,
                "datacenter": row_text,
                "categories": [],
                "price": price,
                "cpu": "",
                "memory": "",
                "ssd": "",
                "band": "",
                "bandwidth": "",
                "in_stock": in_stock,
                "buy_url": buy_url,
            }
        )
    return plans


def check_bwg_stock(
    session: requests.Session,
    state: dict[str, Any],
    is_cold_start: bool,
    bark_url: str,
    dry_run: bool,
) -> bool:
    """监控搬瓦工实时库存页，仅在目标低价套餐由缺货变为有货时告警。"""
    try:
        all_plans = fetch_bwg_stock_plans(session)
    except Exception as exc:
        logger.warning("抓取搬瓦工实时库存页失败，已跳过：%s", exc)
        return False

    target_plans = [
        p
        for p in all_plans
        if is_target_bwg_plan(p["name"], p["datacenter"], p["price"], p.get("categories"))
    ]
    if not target_plans:
        logger.warning("搬瓦工实时库存页未匹配到目标低价套餐（共解析 %d 条）", len(all_plans))
        return False

    bwg_state: dict[str, dict[str, Any]] = state.setdefault("bwg_stock", {})
    changed = False
    checked_time = now_cst_str()

    for plan in target_plans:
        pid = plan["id"]
        prev_entry = bwg_state.get(pid)
        prev_in_stock = bool(prev_entry.get("in_stock", False)) if isinstance(prev_entry, dict) else False
        curr_in_stock = bool(plan["in_stock"])

        if is_cold_start:
            bwg_state[pid] = {
                "name": plan["name"],
                "price": plan["price"],
                "in_stock": curr_in_stock,
            }
            changed = True
            continue

        # 核心条件：从「缺货」变为「有货」
        if (not prev_in_stock) and curr_in_stock:
            spec_parts = [
                f"{plan['cpu']}核" if plan["cpu"] else "",
                plan["memory"],
                plan["ssd"],
                plan["band"],
                plan["bandwidth"],
            ]
            spec_str = " / ".join(part for part in spec_parts if part)
            dc_first = plan["datacenter"].splitlines()[0] if plan["datacenter"] else ""
            msg = f"检测到搬瓦工限量套餐补货！{plan['name']}（${plan['price']:.2f}/年）"
            if spec_str:
                msg += f"，配置：{spec_str}"
            if dc_first:
                msg += f"，机房：{dc_first}"

            alert = AlertItem(
                vendor="搬瓦工",
                summary=f"{plan['name']} ${plan['price']:.2f}/年",
                message=msg,
                pub_time=checked_time,
                promo_hint="常规优惠码参考：BWHCGLUKKB（约 6.77% 折扣）",
                buy_url=plan["buy_url"],
            )
            ok = send_bark_notification(session, bark_url, alert, dry_run=dry_run)
            if not ok:
                logger.warning("搬瓦工套餐 %s (pid=%s) 推送失败，保留原状态待重试", plan["name"], pid)
                continue

        new_entry = {
            "name": plan["name"],
            "price": plan["price"],
            "in_stock": curr_in_stock,
        }
        if prev_entry != new_entry:
            bwg_state[pid] = new_entry
            changed = True

    in_stock_count = sum(1 for p in target_plans if p["in_stock"])
    logger.info(
        "搬瓦工库存页检查完成：追踪 %d 个美西低价目标套餐，当前 %d 个有货",
        len(target_plans),
        in_stock_count,
    )
    return changed


# ---------- 源 5：VMISS 商店页尝试直探（容错模块） ----------


def is_cloudflare_or_blocked(status_code: int, html: str) -> bool:
    if status_code in (403, 503, 429):
        return True
    lower = html[:4000].lower()
    return any(sig in lower for sig in CLOUDFLARE_SIGNATURES)


def parse_vmiss_basic_availability(html: str, page_url: str) -> tuple[bool, str, str]:
    """
    解析 VMISS 商店页中的 Basic 套餐卡片。
    返回: (是否有货, 套餐卡片标题与摘要, 订购链接)
    """
    soup = BeautifulSoup(html, "lxml")

    # 兼容 WHMCS 常见商店模板卡片结构
    cards = soup.select(".product, [id^='product'], .package, .price-table, .pricing-table, .card")
    out_of_stock_markers = ("0 可用", "0 available", "缺货", "out of stock", "sold out", "暂无库存")

    for card in cards:
        title_el = card.select_one(
            ".product-title, .package-name, header, .card-header, h2, h3, h4, .title"
        )
        card_text = card.get_text(" ", strip=True)
        title_text = title_el.get_text(" ", strip=True) if title_el else card_text[:60]

        if not keyword_match(title_text, "Basic"):
            continue

        lower_card = card_text.lower()
        if any(marker in lower_card for marker in out_of_stock_markers):
            return False, title_text, page_url

        # 查找可用的订购链接（排除 disabled 按钮）
        for link in card.select("a[href]"):
            href = (link.get("href") or "").strip()
            classes = " ".join(link.get("class") or []).lower()
            if not href or href.startswith("#") or "disabled" in classes:
                continue
            if any(tok in href.lower() for tok in ("cart.php", "/store/", "order", "pid=")):
                return True, card_text, urljoin(page_url, href)

        return False, title_text, page_url

    return False, "", page_url


def check_vmiss_store_direct(
    state: dict[str, Any],
    is_cold_start: bool,
    bark_url: str,
    dry_run: bool,
) -> bool:
    """尝试直探 VMISS 洛杉矶商店页；遇 403/503/Cloudflare/异常仅打印 warning 并跳过。"""
    probe_session = build_session(with_retry=False)
    notify_session = build_session(with_retry=True)
    store_state: dict[str, bool] = state.setdefault("vmiss_store", {})
    changed = False

    for label, url in VMISS_STORE_TARGETS:
        try:
            resp = probe_session.get(url, timeout=DEFAULT_TIMEOUT)
        except requests.RequestException as exc:
            logger.warning("VMISS 商店直探跳过 [%s]（网络异常）：%s", label, exc)
            continue

        if is_cloudflare_or_blocked(resp.status_code, resp.text):
            logger.warning(
                "VMISS 商店直探跳过 [%s]：命中 HTTP %s 或 Cloudflare 验证页",
                label,
                resp.status_code,
            )
            continue

        if resp.status_code != 200:
            logger.warning("VMISS 商店直探跳过 [%s]：异常状态码 HTTP %s", label, resp.status_code)
            continue

        in_stock, card_summary, order_url = parse_vmiss_basic_availability(resp.text, url)
        prev_in_stock = bool(store_state.get(label, False))

        if is_cold_start:
            store_state[label] = in_stock
            changed = True
            logger.info("[冷启动基线] VMISS 商店 %s Basic 当前状态：%s", label, "有货" if in_stock else "缺货/未检出")
            continue

        if (not prev_in_stock) and in_stock:
            alert = AlertItem(
                vendor="VMISS",
                summary=f"{label} Basic 商店页有货",
                message=f"商店直探发现 {label} Basic 套餐出现可用订购链接：{card_summary}",
                pub_time=now_cst_str(),
                promo_hint="常见循环优惠码：20%OFF / 30%OFF（以结账页为准）",
                buy_url=order_url,
            )
            ok = send_bark_notification(notify_session, bark_url, alert, dry_run=dry_run)
            if not ok:
                logger.warning("VMISS 商店 %s 推送失败，保留原状态待重试", label)
                continue

        if store_state.get(label) != in_stock:
            store_state[label] = in_stock
            changed = True
        logger.info("VMISS 商店直探完成 [%s]：%s", label, "有货" if in_stock else "缺货/未检出")

    return changed


# ---------- 源 6：HostDare 洛杉矶 CN2 GIA 商店页直探（容错模块） ----------


def parse_hostdare_plan_availability(
    html: str,
    target_plan: str,
    page_url: str,
) -> tuple[bool, bool, str, str, str]:
    """
    精准解析 HostDare WHMCS 商店页中的指定套餐卡片（仅精确匹配 CSSD1 / CAMD1，排除高配款）。
    返回: (是否找到目标卡片, 是否有货, 标价文本, 库存状态文本, 商店页链接)
    """
    soup = BeautifulSoup(html, "lxml")

    # 精准选择单个商品卡片，避开 id="products" 的外层容器
    cards = soup.select("div.product, article.product, .package, .price-table, .pricing-table")
    out_of_stock_markers = ("0 available", "0 可用", "out of stock", "缺货", "sold out")
    target_upper = target_plan.strip().upper()

    for card in cards:
        # 优先匹配 WHMCS 标准标题 <header><span id="productXXX-name">CSSD1</span>
        name_el = (
            card.select_one("header span[id$='-name']")
            or card.select_one(".product-title, .package-name, h2, h3, h4")
        )
        if name_el is None:
            header = card.select_one("header")
            if header:
                for span in header.select("span"):
                    if "qty" not in (span.get("class") or []):
                        name_el = span
                        break

        if name_el is None:
            continue

        plan_name = name_el.get_text(" ", strip=True)
        # 严格精准匹配，绝不匹配 CSSD2/3、CAMD2/3 等高配款
        if plan_name.upper() != target_upper:
            continue

        price_el = card.select_one(".product-pricing, .price")
        price_text = (
            re.sub(r"\s+", " ", price_el.get_text(" ", strip=True))
            if price_el
            else "标价见商店页"
        )

        qty_el = card.select_one("header .qty, .qty")
        qty_text = qty_el.get_text(" ", strip=True) if qty_el else ""
        card_text = card.get_text(" ", strip=True)
        lower_qty = qty_text.lower()
        lower_card = card_text.lower()

        # 查找可点击的订购按钮（排除 disabled）
        has_order_btn = False
        for link in card.select("a[href]"):
            href = (link.get("href") or "").strip()
            classes = " ".join(link.get("class") or []).lower()
            if not href or href.startswith("#") or "disabled" in classes:
                continue
            if any(tok in href.lower() for tok in ("/store/", "cart.php", "order", "pid=")):
                has_order_btn = True
                break

        # 库存数量解析优先于按钮存在性（WHMCS 即使 0 Available 也常渲染 Order Now 按钮）
        qty_match = re.search(r"(\d+)\s*(?:available|可用)", qty_text or card_text, flags=re.IGNORECASE)
        if any(marker in lower_qty or marker in lower_card for marker in out_of_stock_markers):
            in_stock = False
            stock_status = qty_text or "0 Available"
        elif qty_match:
            qty_num = int(qty_match.group(1))
            in_stock = qty_num > 0
            stock_status = qty_text or f"{qty_num} Available"
        elif has_order_btn:
            in_stock = True
            stock_status = qty_text or "可订购（有货）"
        else:
            in_stock = False
            stock_status = qty_text or "无可用订购按钮"

        return True, in_stock, price_text, stock_status, page_url

    return False, False, "", "", page_url


def check_hostdare_store_direct(
    state: dict[str, Any],
    is_cold_start: bool,
    bark_url: str,
    dry_run: bool,
) -> bool:
    """直探 HostDare 洛杉矶 CN2 GIA 商店页（仅 CSSD1 / CAMD1）；遇 403/503/Cloudflare/超时仅记 warning 并跳过。"""
    probe_session = build_session(with_retry=False)
    notify_session = build_session(with_retry=True)
    hostdare_state: dict[str, dict[str, Any]] = state.setdefault("hostdare_store", {})
    changed = False

    for plan_name, url in HOSTDARE_STORE_TARGETS:
        try:
            resp = probe_session.get(url, timeout=DEFAULT_TIMEOUT)
        except requests.RequestException as exc:
            logger.warning("HostDare 商店直探跳过 [%s]（网络异常）：%s", plan_name, exc)
            continue

        if is_cloudflare_or_blocked(resp.status_code, resp.text):
            logger.warning(
                "HostDare 商店直探跳过 [%s]：命中 HTTP %s 或 Cloudflare 验证页",
                plan_name,
                resp.status_code,
            )
            continue

        if resp.status_code != 200:
            logger.warning("HostDare 商店直探跳过 [%s]：异常状态码 HTTP %s", plan_name, resp.status_code)
            continue

        found, in_stock, price_text, stock_status, store_url = parse_hostdare_plan_availability(
            resp.text, plan_name, url
        )
        if not found:
            page_soup = BeautifulSoup(resp.text[:4000], "lxml")
            page_title = page_soup.title.get_text(" ", strip=True) if page_soup.title else "(无标题)"
            logger.warning(
                "HostDare 商店直探 [%s] 未定位到对应套餐卡片（HTTP %s, len=%d, title=%r, final_url=%s），疑似遇 WAF/风控或页面变更，已跳过",
                plan_name,
                resp.status_code,
                len(resp.text),
                page_title[:80],
                resp.url,
            )
            continue

        prev_entry = hostdare_state.get(plan_name)
        is_first_baseline = is_cold_start or (prev_entry is None)
        prev_in_stock = bool(prev_entry.get("in_stock", False)) if isinstance(prev_entry, dict) else False

        new_entry = {
            "in_stock": in_stock,
            "price": price_text,
            "stock_text": stock_status,
        }

        if is_first_baseline:
            hostdare_state[plan_name] = new_entry
            changed = True
            logger.info(
                "[首次基线] HostDare %s 当前状态：%s（%s，%s），仅建档不推送",
                plan_name,
                "有货" if in_stock else "无货",
                price_text,
                stock_status,
            )
            continue

        # 仅在从「无货 -> 有货」跳变时触发 Bark 推送
        if (not prev_in_stock) and in_stock:
            custom_body = (
                f"标价：{price_text}\n"
                f"当前库存：{stock_status}\n"
                f"提示：{HOSTDARE_PROMO_TIP}\n"
                f"检测时间：{now_cst_str()}"
            )
            alert = AlertItem(
                vendor="HostDare",
                summary=plan_name,
                message=custom_body,
                pub_time=now_cst_str(),
                promo_hint="DEAL25 / VU6E1H58UY / XW4JNQQJ8L / W3VMAXF40N",
                buy_url=store_url,
                custom_body=custom_body,
            )
            ok = send_bark_notification(notify_session, bark_url, alert, dry_run=dry_run)
            if not ok:
                logger.warning("HostDare %s 推送失败，保留原状态待重试", plan_name)
                continue

        if prev_entry != new_entry:
            hostdare_state[plan_name] = new_entry
            changed = True

        logger.info(
            "HostDare 商店直探完成 [%s]：%s（%s，%s）",
            plan_name,
            "有货" if in_stock else "无货",
            price_text,
            stock_status,
        )

    return changed


# ---------- 状态读写与主流程 ----------


def load_state(state_path: Path) -> tuple[dict[str, Any], bool]:
    """读取 state.json；若不存在则返回空状态并标记冷启动。"""
    if not state_path.exists():
        return {"telegram": {}, "bwg_stock": {}, "vmiss_store": {}, "hostdare_store": {}}, True

    try:
        data = json.loads(state_path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise ValueError("state.json 根节点不是 JSON 对象")
        data.setdefault("telegram", {})
        data.setdefault("bwg_stock", {})
        data.setdefault("vmiss_store", {})
        data.setdefault("hostdare_store", {})
        return data, False
    except Exception as exc:
        logger.warning("读取 state.json 失败（%s），将按冷启动基线重新初始化", exc)
        return {"telegram": {}, "bwg_stock": {}, "vmiss_store": {}, "hostdare_store": {}}, True


def save_state(state_path: Path, state: dict[str, Any]) -> None:
    state["updated_at"] = now_cst_str()
    state_path.write_text(
        json.dumps(state, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    logger.info("已更新状态文件：%s", state_path)


def run_test_push(bark_url: str, dry_run: bool = False) -> int:
    session = build_session(with_retry=True)
    alert = AlertItem(
        vendor="系统测试",
        summary="vps-stock-watcher 推送链路正常",
        message="这是一条来自 vps-stock-watcher 的测试通知。收到此消息说明 Bark 配置与高优先级提醒工作正常。",
        pub_time=now_cst_str(),
        promo_hint="测试通知（无优惠码）",
        buy_url="https://stock.bwg.net",
    )
    ok = send_bark_notification(session, bark_url, alert, dry_run=dry_run)
    return 0 if ok else 1


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="美西电信优化线路 VPS 补货监控脚本")
    parser.add_argument(
        "--test",
        action="store_true",
        help="向 BARK_URL 发送一条测试通知后立即退出",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="仅在控制台打印命中推送内容，不实际调用 Bark 接口",
    )
    parser.add_argument(
        "--state-file",
        type=Path,
        default=DEFAULT_STATE_PATH,
        help="状态持久化文件路径（默认仓库根目录 state.json）",
    )
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    bark_url = os.environ.get("BARK_URL", "").strip()

    if args.test:
        logger.info("进入推送测试模式 (--test)")
        return run_test_push(bark_url, dry_run=args.dry_run)

    state, is_cold_start = load_state(args.state_file)
    if is_cold_start:
        logger.info("未检测到 %s，启动【首次冷启动保护】：仅记录基线，不推送历史消息", args.state_file.name)

    session = build_session(with_retry=True)
    changed = False

    changed |= check_telegram_channels(session, state, is_cold_start, bark_url, dry_run=args.dry_run)
    changed |= check_bwg_stock(session, state, is_cold_start, bark_url, dry_run=args.dry_run)
    changed |= check_vmiss_store_direct(state, is_cold_start, bark_url, dry_run=args.dry_run)
    changed |= check_hostdare_store_direct(state, is_cold_start, bark_url, dry_run=args.dry_run)

    if changed or is_cold_start:
        save_state(args.state_file, state)
    else:
        logger.info("本轮监控结束：所有状态均无变化，无需写入 state.json")

    return 0


if __name__ == "__main__":
    sys.exit(main())

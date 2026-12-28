#!/usr/bin/env python3
"""
交互式配置脚本：将 iPhone Bark 推送地址安全写入 GitHub 仓库 Secret (BARK_URL)，
并自动校验格式、发送测试通知验证连通性（密钥不写入本地代码仓库）。
"""

from __future__ import annotations

import json
import re
import subprocess
import sys
import urllib.error
import urllib.request
from urllib.parse import urlparse

REPO = "cxty4034/vps-stock-watcher"
WORKFLOW_FILE = "watch.yml"


def mask_bark_url(url: str) -> str:
    parsed = urlparse(url)
    key = parsed.path.strip("/")
    if len(key) <= 6:
        masked_key = "***"
    else:
        masked_key = f"{key[:4]}***{key[-4:]}"
    return f"{parsed.scheme}://{parsed.netloc}/{masked_key}"


def normalize_bark_url(raw: str) -> str:
    """清理首尾空格/引号，并自动截断 Bark App 示例链接末尾多余的演示文案路径。"""
    cleaned = raw.strip().strip('"').strip("'").strip()
    if not cleaned:
        return ""
    if not re.match(r"^https?://", cleaned, flags=re.IGNORECASE):
        raise ValueError("地址必须以 https:// 或 http:// 开头")

    parsed = urlparse(cleaned)
    if not parsed.netloc:
        raise ValueError("未能识别域名，请确认粘贴的是完整的 Bark 推送地址")

    segments = [seg for seg in parsed.path.split("/") if seg]
    if not segments:
        raise ValueError("地址中缺少 Bark 设备 Key（形如 https://api.day.app/你的Key）")

    # Bark App 复制示例常带 /这里改成你自己的推送内容，只保留第一段作为设备 Key
    device_key = segments[0]
    return f"{parsed.scheme}://{parsed.netloc}/{device_key}"


def has_existing_secret() -> bool:
    result = subprocess.run(
        ["gh", "secret", "list", "--repo", REPO],
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        return False
    return any(line.split()[0] == "BARK_URL" for line in result.stdout.splitlines() if line.strip())


def test_bark_connectivity(bark_url: str) -> bool:
    payload = json.dumps(
        {
            "title": "【VPS补货】配置校验成功",
            "body": "本地校验已连通你的 iPhone Bark，接下来将自动写入 GitHub Secret。",
            "level": "timeSensitive",
            "url": "https://stock.bwg.net",
            "group": "VPS补货",
        }
    ).encode("utf-8")
    req = urllib.request.Request(
        bark_url,
        data=payload,
        headers={"Content-Type": "application/json; charset=utf-8"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            return resp.status == 200
    except urllib.error.HTTPError as exc:
        print(f"[失败] Bark 返回 HTTP {exc.code}，请核对设备 Key 是否完整。")
        return False
    except Exception as exc:
        print(f"[失败] 连接 Bark 异常：{exc}")
        return False


def main() -> int:
    print("=== vps-stock-watcher Bark 推送交互配置 ===")
    exists = has_existing_secret()
    print(f"目标私有仓库：{REPO}")
    print(f"当前 BARK_URL Secret 状态：{'已配置（直接回车保留原值）' if exists else '未配置'}")
    print("提示：从 iPhone Bark App 首页复制任意一条示例链接直接粘贴即可，脚本会自动提取设备 Key。")

    raw = input("\n请粘贴你的 Bark 推送地址：").strip()
    if not raw:
        if exists:
            print("已保留现有 BARK_URL，未做修改。")
            return 0
        print("未输入内容，已退出。")
        return 1

    try:
        bark_url = normalize_bark_url(raw)
    except ValueError as exc:
        print(f"[格式错误] {exc}")
        return 1

    print(f"已识别并格式化地址（脱敏显示）：{mask_bark_url(bark_url)}")
    print("正在发送一条实时测试通知到你的 iPhone...")
    if not test_bark_connectivity(bark_url):
        confirm = input("连通性测试未通过，是否仍要强制写入 GitHub Secret？(y/N)：").strip().lower()
        if confirm != "y":
            print("已取消写入。")
            return 1
    else:
        print("[成功] 测试通知已发出，请查看 iPhone 是否弹出提醒。")

    print(f"正在将 BARK_URL 安全写入 GitHub 私有仓库 Secret ({REPO})...")
    res = subprocess.run(
        ["gh", "secret", "set", "BARK_URL", "--repo", REPO],
        input=bark_url,
        text=True,
        capture_output=True,
    )
    if res.returncode != 0:
        print(f"[失败] 写入 GitHub Secret 失败：{res.stderr.strip()}")
        return 1
    print("[成功] GitHub Secret BARK_URL 已更新（本地未保存任何明文密钥）。")

    trigger = input("\n是否立即在 GitHub Actions 触发一次云端冷启动基线建档？(Y/n)：").strip().lower()
    if trigger in ("", "y", "yes"):
        run_res = subprocess.run(
            ["gh", "workflow", "run", WORKFLOW_FILE, "--repo", REPO],
            capture_output=True,
            text=True,
        )
        if run_res.returncode == 0:
            print("[成功] 已触发云端冷启动任务，约 30 秒后仓库会自动生成 state.json，随后每 10 分钟自动巡检。")
            print(f"查看运行日志：https://github.com/{REPO}/actions")
        else:
            print(f"[提示] 自动触发失败（可稍后在网页手动点 Run workflow）：{run_res.stderr.strip()}")

    return 0


if __name__ == "__main__":
    sys.exit(main())

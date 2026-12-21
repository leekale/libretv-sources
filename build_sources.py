#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
build_sources.py — LibreTV 源清单构建器

流程：
  1. 读取候选采集站：sources.txt（每行一个） + 环境变量 UPSTREAM_LISTS
  2. 并发健康检查：请求 Apple CMS 接口，校验返回 JSON、列表条数与响应耗时
  3. 生成 LibreTV 可直接订阅的 JSON，以及一份 Markdown 体检报告

用法：
  python build_sources.py                    # 健康检查并生成 output/
  python build_sources.py --check-play 3     # 额外抽检前 3 条播放地址是否可访问
  python build_sources.py --timeout 8 --concurrency 16

输出：
  output/sources.json   LibreTV 原生订阅格式（{"sources": [...]}）
  output/tvbox.json     TVBox / TVBox 兼容格式（{"sites": [...]}）
  output/report.md      体检报告（表格）
  output/stats.json     汇总统计

注意：
  本脚本只做「可达性探测」，不抓取、不存储、不分发任何影视内容。
  采集站内容合法性由各站点自行负责，请仅用于个人学习研究。
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit
from urllib.request import Request, urlopen

ROOT = Path(__file__).resolve().parent
OUT_DIR = ROOT / "output"
SOURCES_FILE = ROOT / "sources.txt"

UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)
MAX_BYTES = 2 * 1024 * 1024


# --------------------------------------------------------------------------- #
# 工具函数
# --------------------------------------------------------------------------- #
def now_utc() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")


def normalize_url(raw: str) -> str:
    """补全协议、去掉首尾空白与末尾斜杠。"""
    url = (raw or "").strip().strip('"').strip("'")
    if not url:
        return ""
    if not url.startswith(("http://", "https://")):
        url = "http://" + url
    return url.rstrip("/")


def guess_name(url: str) -> str:
    """没写名字时用域名兜底。"""
    host = urlsplit(url).netloc or url
    return host.replace("www.", "")


def probe_url(api: str, ac: str = "list") -> str:
    """把接口改写成探测地址：保留原有参数，替换/追加 ac 参数。"""
    parts = urlsplit(api)
    query = dict(parse_qsl(parts.query, keep_blank_values=True))
    query["ac"] = ac
    return urlunsplit(
        (parts.scheme, parts.netloc, parts.path, urlencode(query), parts.fragment)
    )


def fetch_json(url: str, timeout: float) -> dict:
    req = Request(
        url,
        headers={
            "User-Agent": UA,
            "Accept": "application/json,text/plain,*/*",
            "Accept-Language": "zh-CN,zh;q=0.9",
        },
    )
    with urlopen(req, timeout=timeout) as resp:
        raw = resp.read(MAX_BYTES)
    text = raw.decode("utf-8", errors="ignore").strip()
    # 少数站点返回前带 BOM 或多余空白
    if text.startswith("\ufeff"):
        text = text.lstrip("\ufeff")
    return json.loads(text)


def pick_items(payload: dict) -> list:
    """兼容不同采集站的返回结构。"""
    if not isinstance(payload, dict):
        return []
    for key in ("list", "data", "result", "videos"):
        value = payload.get(key)
        if isinstance(value, list):
            return value
        if isinstance(value, dict):
            for sub in ("list", "data"):
                if isinstance(value.get(sub), list):
                    return value[sub]
    return []


# --------------------------------------------------------------------------- #
# 候选源读取
# --------------------------------------------------------------------------- #
def load_from_file() -> list[dict]:
    if not SOURCES_FILE.exists():
        return []
    items = []
    for line in SOURCES_FILE.read_text(encoding="utf-8", errors="ignore").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if "|" in line:
            name, url = line.split("|", 1)
        else:
            name, url = "", line
        url = normalize_url(url)
        if not url:
            continue
        items.append({"name": (name.strip() or guess_name(url)), "url": url})
    return items


def load_from_upstream() -> list[dict]:
    """支持 UPSTREAM_LISTS 环境变量：逗号分隔的 JSON 订阅地址。

    接受 {"sources":[{name,url}]} 或 TVBox 的 {"sites":[{name,api}]} 两种格式。
    """
    raw = os.environ.get("UPSTREAM_LISTS", "").strip()
    if not raw:
        return []
    items = []
    for link in [x.strip() for x in raw.split(",") if x.strip()]:
        try:
            payload = fetch_json(link, 20)
        except Exception as exc:  # noqa: BLE001
            print(f"[warn] 上游清单拉取失败 {link}: {exc}", file=sys.stderr)
            continue
        if isinstance(payload, dict) and isinstance(payload.get("sources"), list):
            for entry in payload["sources"]:
                url = normalize_url(entry.get("url", ""))
                if url:
                    items.append({"name": entry.get("name") or guess_name(url), "url": url})
        elif isinstance(payload, dict) and isinstance(payload.get("sites"), list):
            for entry in payload["sites"]:
                url = normalize_url(entry.get("api", ""))
                if url:
                    items.append({"name": entry.get("name") or guess_name(url), "url": url})
    return items


def dedupe(items: list[dict]) -> list[dict]:
    seen, result = set(), []
    for item in items:
        key = item["url"].lower()
        if key in seen:
            continue
        seen.add(key)
        result.append(item)
    return result


# --------------------------------------------------------------------------- #
# 健康检查
# --------------------------------------------------------------------------- #
def check_one(item: dict, timeout: float) -> dict:
    url = item["url"]
    started = time.perf_counter()
    result = {
        "name": item["name"],
        "url": url,
        "ok": False,
        "status": "失败",
        "latency_ms": None,
        "count": 0,
        "categories": [],
        "error": "",
    }
    try:
        payload = fetch_json(probe_url(url, "list"), timeout)
        items = pick_items(payload)
        if not items:  # 有的站点只认 ac=videolist
            payload = fetch_json(probe_url(url, "videolist"), timeout)
            items = pick_items(payload)

        result["latency_ms"] = round((time.perf_counter() - started) * 1000)
        result["count"] = len(items)
        categories = {
            str(it.get("type_name")).strip()
            for it in items
            if isinstance(it, dict) and it.get("type_name")
        }
        result["categories"] = sorted(c for c in categories if c)[:8]

        if items:
            result["ok"] = True
            result["status"] = "正常"
        else:
            result["status"] = "无数据"
            result["error"] = "接口可访问但列表为空"
    except HTTPError as exc:
        result["latency_ms"] = round((time.perf_counter() - started) * 1000)
        result["status"] = f"HTTP {exc.code}"
        result["error"] = f"HTTP {exc.code}"
    except URLError as exc:
        result["latency_ms"] = round((time.perf_counter() - started) * 1000)
        result["status"] = "连不上"
        result["error"] = str(exc.reason)[:120]
    except json.JSONDecodeError:
        result["latency_ms"] = round((time.perf_counter() - started) * 1000)
        result["status"] = "非 JSON"
        result["error"] = "返回内容不是 JSON（可能被防护页拦截）"
    except Exception as exc:  # noqa: BLE001
        result["latency_ms"] = round((time.perf_counter() - started) * 1000)
        result["status"] = "异常"
        result["error"] = f"{type(exc).__name__}: {exc}"[:120]
    return result


def check_playable(result: dict, timeout: float, limit: int) -> None:
    """抽检播放地址：取详情接口第一条 m3u8，判断是否可访问。"""
    if not result["ok"] or limit <= 0:
        return
    try:
        payload = fetch_json(probe_url(result["url"], "videolist"), timeout)
        items = pick_items(payload)[:limit]
        playable = 0
        for item in items:
            play_url = str(item.get("vod_play_url") or "")
            if not play_url:
                continue
            first = play_url.split("#")[0]
            episode = first.split("$")[-1] if "$" in first else first
            if not episode.startswith("http"):
                continue
            req = Request(episode, headers={"User-Agent": UA, "Range": "bytes=0-1"})
            try:
                with urlopen(req, timeout=timeout) as resp:
                    if resp.status in (200, 206):
                        playable += 1
            except Exception:  # noqa: BLE001
                continue
        result["playable"] = playable
    except Exception:  # noqa: BLE001
        result["playable"] = None


# --------------------------------------------------------------------------- #
# 输出
# --------------------------------------------------------------------------- #
def write_outputs(results: list[dict], checked_at: str) -> dict:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    ok_list = [r for r in results if r["ok"]]
    ok_list.sort(key=lambda r: (r["latency_ms"] or 10**9))

    sources_payload = {
        "name": "libretv-sources",
        "updated": checked_at,
        "count": len(ok_list),
        "sources": [
            {
                "name": r["name"],
                "url": r["url"],
                "latency_ms": r["latency_ms"],
                "categories": r["categories"],
            }
            for r in ok_list
        ],
    }
    (OUT_DIR / "sources.json").write_text(
        json.dumps(sources_payload, ensure_ascii=False, indent=2), encoding="utf-8"
    )

    tvbox_payload = {
        "sites": [
            {
                "key": f"src{i:02d}",
                "name": r["name"],
                "type": 1,
                "api": r["url"],
                "searchable": 1,
                "quickSearch": 1,
                "filterable": 0,
            }
            for i, r in enumerate(ok_list, 1)
        ]
    }
    (OUT_DIR / "tvbox.json").write_text(
        json.dumps(tvbox_payload, ensure_ascii=False, indent=2), encoding="utf-8"
    )

    stats = {
        "checked_at": checked_at,
        "total": len(results),
        "ok": len(ok_list),
        "failed": len(results) - len(ok_list),
        "avg_latency_ms": round(
            sum(r["latency_ms"] or 0 for r in ok_list) / len(ok_list)
        )
        if ok_list
        else 0,
    }
    (OUT_DIR / "stats.json").write_text(
        json.dumps(stats, ensure_ascii=False, indent=2), encoding="utf-8"
    )

    lines = [
        "# 源体检报告",
        "",
        f"- 检查时间：{checked_at}",
        f"- 候选总数：{stats['total']}　可用：{stats['ok']}　失败：{stats['failed']}",
        f"- 可用源平均响应：{stats['avg_latency_ms']} ms",
        "",
        "| 状态 | 源名称 | 接口 | 耗时 | 条数 | 备注 |",
        "| --- | --- | --- | --- | --- | --- |",
    ]
    for r in sorted(results, key=lambda x: (not x["ok"], x["latency_ms"] or 10**9)):
        lines.append(
            "| {status} | {name} | `{url}` | {lat} | {cnt} | {err} |".format(
                status="✅" if r["ok"] else "❌",
                name=r["name"],
                url=r["url"],
                lat=f"{r['latency_ms']} ms" if r["latency_ms"] is not None else "-",
                cnt=r["count"] or "-",
                err=(r["error"] or "-").replace("|", "\\|"),
            )
        )
    if not results:
        lines += ["", "> 本次没有任何候选源。请在 `sources.txt` 中按 `名称|接口地址` 填写后重跑。"]
    lines += [
        "",
        "---",
        "",
        "> 本报告仅记录探测结果，不涉及任何影视内容本身。",
    ]
    (OUT_DIR / "report.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    return stats


# --------------------------------------------------------------------------- #
# 入口
# --------------------------------------------------------------------------- #
def main() -> int:
    parser = argparse.ArgumentParser(description="构建 LibreTV 源清单")
    parser.add_argument("--timeout", type=float, default=8.0, help="单源请求超时（秒）")
    parser.add_argument("--concurrency", type=int, default=12, help="并发数")
    parser.add_argument("--check-play", type=int, default=0, metavar="N", help="每个源抽检 N 条播放地址")
    args = parser.parse_args()

    candidates = dedupe(load_from_file() + load_from_upstream())
    checked_at = now_utc()
    print(f"[info] 候选源 {len(candidates)} 个，开始检查...")

    results: list[dict] = []
    if candidates:
        with ThreadPoolExecutor(max_workers=max(1, args.concurrency)) as pool:
            futures = {
                pool.submit(check_one, item, args.timeout): item for item in candidates
            }
            for future in as_completed(futures):
                res = future.result()
                results.append(res)
                print(
                    f"  [{res['status']}] {res['name']} "
                    f"({res['latency_ms']} ms, {res['count']} 条)"
                )
        if args.check_play > 0:
            print(f"[info] 抽检播放地址（每源 {args.check_play} 条）...")
            with ThreadPoolExecutor(max_workers=max(1, args.concurrency)) as pool:
                list(pool.map(lambda r: check_playable(r, args.timeout, args.check_play), results))

    stats = write_outputs(results, checked_at)
    print(
        f"[done] 可用 {stats['ok']}/{stats['total']}，"
        f"平均延迟 {stats['avg_latency_ms']} ms，输出目录 {OUT_DIR}"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())

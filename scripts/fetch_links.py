#!/usr/bin/env python3
"""自动补全下载链接映射（零浏览器、零 Cookie、零爬虫维护）。

两层数据源：
  1) King-ZF/ltx-catalogue 的每日全量 CSV（10145 部，links 100% 为同源 ed2k）
     https://raw.githubusercontent.com/King-ZF/ltx-catalogue/main/data/ltx_catalogue.csv
  2) sukebei.nyaa.si 公开 RSS：对 CSV 尚未收录的新番号按番号查询，
     每条 RSS 自带 <nyaa:infoHash>，直接拼成 magnet（无需详情页、无需过 CF）

结果合并写入 data/ed2k-import.json，供 scripts/backfill_links.py 回填。
手工在该文件里追加的链接会被保留，不会被覆盖。

环境变量（可选）：
  CATALOGUE_URL      CSV 地址，设为 none 可跳过 CSV
  NYAA_MAX_PER_RUN   单次最多查询新番号数，默认 40
  NYAA_DELAY         每次请求间隔秒数，默认 0.5
"""
import csv
import io
import json
import os
import re
import sys
import time
import urllib.parse
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PENDING = os.path.join(ROOT, "data", "pending_items.json")
IMPORT = os.path.join(ROOT, "data", "ed2k-import.json")
CHECKED = os.path.join(ROOT, "data", "nyaa-checked.json")

CATALOGUE_URL = os.environ.get(
    "CATALOGUE_URL",
    "https://raw.githubusercontent.com/King-ZF/ltx-catalogue/main/data/ltx_catalogue.csv",
)
NYAA_BASE = os.environ.get("NYAA_BASE", "https://sukebei.nyaa.si").rstrip("/")
MAX_PER_RUN = int(os.environ.get("NYAA_MAX_PER_RUN", "40"))
DELAY = float(os.environ.get("NYAA_DELAY", "0.5"))
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
TRACKERS = [
    "http://sukebei.tracker.wf:8888/announce",
    "udp://tracker.opentrackr.org:1337/announce",
]


def log(*a):
    print("[fetch-links]", *a, flush=True)


def load_json(path, default):
    try:
        with open(path, encoding="utf-8-sig") as f:
            return json.load(f)
    except FileNotFoundError:
        return default
    except Exception as e:
        log("读取失败", os.path.basename(path), str(e)[:80])
        return default


def save_json(path, obj):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8", newline="\n") as f:
        json.dump(obj, f, ensure_ascii=False, separators=(",", ":"))
    os.replace(tmp, path)


def fetch_text(url, timeout=45):
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read().decode("utf-8", "replace")


def add_to_map(mapping, code, links):
    code = (code or "").upper().strip()
    if not code:
        return 0
    bucket = mapping.setdefault(code, [])
    n = 0
    for x in links:
        x = (x or "").strip()
        if x.startswith(("ed2k://", "magnet:")) and x not in bucket:
            bucket.append(x)
            n += 1
    return n


def from_catalogue(mapping):
    if not CATALOGUE_URL or CATALOGUE_URL.lower() == "none":
        return 0
    try:
        text = fetch_text(CATALOGUE_URL, timeout=60)
        total = 0
        for row in csv.DictReader(io.StringIO(text)):
            links = re.split(r"\s+\|\s+", row.get("links") or "")
            total += add_to_map(mapping, row.get("code"), links)
        log("CSV 目录导入链接:", total, "条")
        return total
    except Exception as e:
        log("CSV 目录不可用（跳过）:", str(e)[:100])
        return 0


def pick_tag(block, tag):
    m = re.search(rf"<{tag}>([\s\S]*?)</{tag}>", block)
    return m.group(1).strip() if m else ""


def gib(size_text):
    m = re.search(r"([\d.]+)\s*(GiB|MiB|KiB|B)", size_text or "", re.I)
    if not m:
        return 0
    v = float(m.group(1))
    return v * {"GIB": 1024, "MIB": 1, "KIB": 1 / 1024, "B": 1 / 1048576}.get(m.group(2).upper(), 0)


def score(size_text, title):
    s = 100 if "LTX" in title.upper() else 0
    s += 20 if any(k in title.upper() for k in ("MOSAIC", "1080P", "HD")) else 0
    return s + min(gib(size_text), 50) / 10


def make_magnet(info_hash, code, size_text):
    dn = f"{code} [{size_text}]" if size_text else code
    parts = ["magnet:?xt=urn:btih:" + info_hash.lower(), "dn=" + urllib.parse.quote(dn)]
    parts += ["tr=" + urllib.parse.quote(tr, safe="") for tr in TRACKERS]
    return "&".join(parts)


def from_nyaa(mapping, codes):
    checked = load_json(CHECKED, {}) or {}
    if not isinstance(checked, dict):
        checked = {}
    todo = [c for c in codes if not checked.get(c)][:MAX_PER_RUN]
    log("待补番号:", len(codes), "本轮查询 sukebei:", len(todo))
    found = 0
    for i, code in enumerate(todo, 1):
        try:
            url = f"{NYAA_BASE}/?page=rss&q={urllib.parse.quote(code)}"
            xml = fetch_text(url, timeout=15)
            pat = re.compile(r"\b" + re.escape(code) + r"\b", re.I)
            hits = {}
            for block in re.findall(r"<item>([\s\S]*?)</item>", xml):
                title = pick_tag(block, "title")
                h = pick_tag(block, "nyaa:infoHash").lower()
                if not re.fullmatch(r"[0-9a-f]{40}", h) or not pat.search(title):
                    continue
                sz = pick_tag(block, "nyaa:size")
                if h not in hits or score(sz, title) > score(*hits[h]):
                    hits[h] = (sz, title)
            checked[code] = int(time.time())
            ranked = sorted(hits.items(), key=lambda kv: score(*kv[1]), reverse=True)
            magnets = [make_magnet(h, code, v[0]) for h, v in ranked[:2]]
            if magnets:
                add_to_map(mapping, code, magnets)
                found += 1
                log("sukebei 命中", code, len(magnets), "条")
        except Exception as e:
            log("sukebei 查询失败", code, str(e)[:80])
        if i < len(todo) and DELAY > 0:
            time.sleep(DELAY)
    save_json(CHECKED, checked)
    log("sukebei 新增命中番号:", found)


def main():
    mapping = load_json(IMPORT, {}) or {}
    if not isinstance(mapping, dict):
        mapping = {}
    before = sum(len(v) for v in mapping.values() if isinstance(v, list))
    log("已有补链映射:", len(mapping), "个番号 /", before, "条链接")

    from_catalogue(mapping)

    pending_doc = load_json(PENDING, {"items": []})
    items = pending_doc.get("items", []) if isinstance(pending_doc, dict) else []
    codes = []
    seen = set()
    for it in sorted(items, key=lambda x: x.get("added_at", 0), reverse=True):
        code = (it.get("code") or "").upper().strip()
        if code and code not in seen and not mapping.get(code):
            seen.add(code)
            codes.append(code)
    from_nyaa(mapping, codes)

    save_json(IMPORT, mapping)
    log("写入", os.path.basename(IMPORT), ":", len(mapping), "个番号 /",
        sum(len(v) for v in mapping.values()), "条链接")
    return 0


if __name__ == "__main__":
    sys.exit(main())

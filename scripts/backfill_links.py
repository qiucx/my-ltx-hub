#!/usr/bin/env python3
"""把「待补链接」新片与主库隔离，并按番号自动回填下载链接。

数据流：
  sync_javdb.py 抓 JavDB 新片（无 ed2k）-> 本脚本检查：
    1) 能从库内已确认链接 / data/ed2k-import.json 找到同番号链接 -> 回填并留在/移回 data/movies.json
    2) 找不到链接 -> 移入 data/pending_items.json，不再污染主列表
  之后只需把浏览器采集到的 ed2k 按番号追加到 data/ed2k-import.json，
  下一次 Actions 运行就会自动补链并重新上架。

data/ed2k-import.json 格式：
  {"AGMX-282": ["ed2k://|file|...|/"], "SIMP-027": "ed2k://|file|...|/"}
"""
import json
import os
import re
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA = os.path.join(ROOT, "data", "movies.json")
PENDING = os.path.join(ROOT, "data", "pending_items.json")
IMPORT = os.path.join(ROOT, "data", "ed2k-import.json")


def log(*a):
    print("[backfill]", *a, flush=True)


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


def size_of(link):
    m = re.search(r"ed2k://\|file\|[^|]*\|(\d+)\|", link or "")
    return int(m.group(1)) if m else 0


def link_type(link):
    if (link or "").startswith("magnet:"):
        return "magnet"
    if (link or "").startswith("ed2k://"):
        return "ed2k"
    return ""


def pick_link(links, pending_links):
    """与前端一致：优先取不在 pending_links 中的已确认链接，再取体积最大者。"""
    confirmed = [x for x in links if x not in pending_links]
    pool = confirmed if confirmed else links
    best = ""
    for x in pool:
        if not best or size_of(x) > size_of(best):
            best = x
    return best, bool(not confirmed and best in pending_links)


def finalize(it):
    links = it.get("links") or []
    pending_links = it.get("pending_links") or []
    best, is_pending = pick_link(links, pending_links)
    it["link"] = best
    it["linkPending"] = is_pending
    it["linkType"] = link_type(best)
    it["size"] = size_of(best) if not is_pending else 0
    if not links:
        it["pending"] = True
        it["linkPending"] = True


def add_to_pool(pool, code, links):
    code = (code or "").upper()
    valid = [x for x in links if x]
    if not code or not valid:
        return
    bucket = pool.setdefault(code, [])
    for x in valid:
        if x not in bucket:
            bucket.append(x)


def main():
    data = load_json(DATA, None)
    if not isinstance(data, dict) or not isinstance(data.get("items"), list):
        log("找不到有效的", DATA)
        return 1

    items = data["items"]
    pending_doc = load_json(PENDING, {"items": []})
    if not isinstance(pending_doc, dict) or not isinstance(pending_doc.get("items"), list):
        pending_doc = {"items": []}
    pending_items = pending_doc["items"]
    import_map = load_json(IMPORT, {}) or {}

    log("主库:", len(items), "待补池:", len(pending_items), "补链映射:", len(import_map))

    # 1) 构建 code -> [link] 池：主库 + 待补池的已确认链接，以及 resources 字段
    pool = {}
    for it in items + pending_items:
        pending_set = set(it.get("pending_links") or [])
        links = [x for x in (it.get("links") or []) if x and x not in pending_set]
        for r in (it.get("resources") or []):
            if isinstance(r, dict) and not r.get("pending") and r.get("link"):
                links.append(r["link"])
        add_to_pool(pool, it.get("code"), links)

    # 2) 导入外部采集的 ed2k/磁力映射
    imported = 0
    for code, val in import_map.items():
        links = [val] if isinstance(val, str) else (val or [])
        before = len(pool.get(code.upper(), []))
        add_to_pool(pool, code, links)
        imported += len(pool.get(code.upper(), [])) - before
    if imported:
        log("新增外部补链:", imported, "条")

    # 3) 主库里空链接条目：命中则补链，未命中则转入待补池
    moved_to_pending = []
    filled = 0
    kept = []
    for it in items:
        code = (it.get("code") or "").upper()
        links = list(it.get("links") or [])
        if not links and code in pool:
            it["links"] = list(pool[code])
            it["pending"] = False
            it["waiting"] = False
            filled += 1
        if not it.get("links"):
            moved_to_pending.append(it)
            continue
        finalize(it)
        kept.append(it)
    items = kept
    pending_items = moved_to_pending + pending_items

    # 4) 待补池：命中则回填并移回主库，未命中留在待补池
    seen = {x.get("code", "").upper() for x in items}
    promoted = 0
    remain = []
    for it in pending_items:
        code = (it.get("code") or "").upper()
        if code in pool and code not in seen:
            it["links"] = list(pool[code])
            it["pending"] = False
            it["waiting"] = False
            finalize(it)
            items.insert(0, it)
            seen.add(code)
            promoted += 1
            filled += 1
        elif code not in seen:
            finalize(it)
            remain.append(it)
            seen.add(code)

    # 5) 主库去重（同番号只保留一条）
    deduped = []
    seen_main = set()
    for it in items:
        code = (it.get("code") or "").upper()
        if code in seen_main:
            continue
        seen_main.add(code)
        deduped.append(it)

    data["items"] = deduped
    pending_doc["items"] = remain
    save_json(DATA, data)
    save_json(PENDING, pending_doc)
    log("回填:", filled, "新隔离:", len(moved_to_pending), "重新上架:", promoted,
        "| 主库:", len(deduped), "待补池:", len(remain))
    return 0


if __name__ == "__main__":
    sys.exit(main())

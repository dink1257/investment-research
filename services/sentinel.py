"""新闻哨兵（方案 §3.6）：匹配 + 规则分级 + 去重 + 异动联动 + 推送。

- 匹配：watchlist 股票代码 + 简称 + 行业关键词表（配置已定稿 6 组 33 词）。
  代码/简称命中归属到标的；仅关键词命中记为行业项（symbol=''，标题加 [行业] 前缀）。
- 分级（规则先行，LLM 只做摘要）：用配置 grades 表——紧急立即推、
  重要摘要推、一般只记账本不推。回购例外（2026-12-04 用户定）：不
  再一律 important，按市值比例分级——比例 ≥0.2% 或金额 >5 亿元即
  important，否则只记账；计划按金额上限算、进度按累计（或当次）算；
  比例优先用公告自带的占总股本%，没有才用金额 / 总市值算。
- 去重：同标的 + 24 小时窗口，只推一次。标题归一化后完全一致或
  difflib 相似度 ≥0.80 判重复；再加事件级判断——同标的同分级词且
  金额重合，或回购同日，即同一事件；新条金额更大时 supersede
  （累计 supersede 当日），放行。
- 推送：一轮的重要项合并成一条摘要推（2026-12-04 用户定），摘要
  给比例前五条；紧急仍立即单推；不同轮次间隔远超一分钟，分开推。
- 联动：监控流先查哨兵账本（近 7 天）再搜因；debate.get_cause_brief 已接。
- 抓取层（AkShare）：2026-10-27 在本环境实测，东财与巨潮 host 均超时
  （curl 28 / 120 秒无响应），故抓取函数全部 try/except 降级：
  取不到只记源状态、不造假条目；部署环境（Actions）网络不同，到时再验 live。
  连续 2 天取不到数据的源触发一次告警（方案 §3.6 维护对策）。
"""
import argparse
import difflib
import json
import os
import re
import string
import sys
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

# 以脚本方式运行时（python3 services/sentinel.py）也要能 import 同级包
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import yaml  # noqa: E402

from agents import llm as llm_mod
from core import budget as budget_mod
from ledger import ledger as ledger_mod
from push import push as push_mod

BEIJING = ZoneInfo("Asia/Shanghai")
DEDUP_HOURS = 24
SIMILARITY = 0.80

BUYBACK_KEYWORD = "回购"
# 回购分级默认值（config.yaml sentinel.buyback 可覆盖；用户 2026-12-04 定）：
# 比例 >= 0.2% 或金额 > 5 亿元即 important，否则只记账。
BUYBACK_RATIO_DEFAULT = 0.002
BUYBACK_AMOUNT_YUAN_DEFAULT = 500_000_000

_MONEY_RE = re.compile(r"(\d+(?:\.\d+)?)\s*(亿元|亿|万元|万|元)(?!股)")
_SHARES_WAN_RE = re.compile(r"(\d+(?:\.\d+)?)\s*万股")
_SHARES_RE = re.compile(r"(\d+(?:\.\d+)?)\s*股")
_PCT_RE = re.compile(r"占总股本\s*(\d+(?:\.\d+)?)\s*[％%]")
_DATE_RE = re.compile(r"(\d{1,2})月(\d{1,2})日")
_PLAN_RE = re.compile(r"提议|拟|计划|预案")


def _parse_event_date(text, now):
    """事件日期：显式 M 月 D 日优先；其次 今日/昨日；都没有返回 None
    （调用方用抓取日兜底——新闻默认讲当天的事）。"""
    m = _DATE_RE.search(text)
    if m:
        month, day = int(m.group(1)), int(m.group(2))
        year = now.year
        if now.month == 1 and month == 12:
            year -= 1
        try:
            return datetime(year, month, day, tzinfo=BEIJING).date()
        except ValueError:
            return None
    if "今日" in text:
        return now.date()
    if "昨日" in text:
        return (now - timedelta(days=1)).date()
    return None


def parse_event(title, content, now):
    """从标题 + 正文解析事件要素：事件日期、金额（元）、股数、
    占总股本%、计划/进度。解析不到的字段为 None/空列表，调用方按
    缺失降级，不编造。金额取文本里的最大值：计划即上限，进度即
    累计（或当次）。股数只作解析校验，不参与分级与去重（万股四舍
    五入后与股数未必相等，如 9.92 万股 vs 99162 股）。"""
    text = f"{title} {content or ''}"
    money = []
    for num, unit in _MONEY_RE.findall(text):
        val = float(num)
        if unit in ("亿元", "亿"):
            money.append(val * 1e8)
        elif unit in ("万元", "万"):
            money.append(val * 1e4)
        else:
            money.append(val)
    shares = [float(n) * 1e4 for n in _SHARES_WAN_RE.findall(text)]
    shares += [float(n) for n in _SHARES_RE.findall(text)]
    pct_m = _PCT_RE.search(text)
    return {
        "symbol": None,
        "keyword": None,
        "date": _parse_event_date(text, now),
        "amounts_yuan": money,
        "shares": shares,
        "pct": float(pct_m.group(1)) / 100.0 if pct_m else None,
        "kind": "plan" if _PLAN_RE.search(text) else "progress",
    }


def same_event(a, b):
    """同一事件：同标的 + 同分级词，且（金额重合 或 回购同日）。
    金额重合：改写标题常换数字写法（9.92 万股 vs 99162 股），金额
    （5009.16 万元）不变；回购同日：同一天同一份公告的两条报道
    （当日回购 vs 累计回购）金额不同、日期相同。同日规则会把同一天
    两件不同的回购事并掉（用户 2026-12-04 已知并接受；金额最大者
    胜出，信息损失有限）。"""
    if a.get("symbol") != b.get("symbol"):
        return False
    if not a.get("keyword") or a["keyword"] != b.get("keyword"):
        return False
    if set(a.get("amounts_yuan") or []) & set(b.get("amounts_yuan") or []):
        return True
    if a["keyword"] == BUYBACK_KEYWORD and a.get("date") and \
            a["date"] == b.get("date"):
        return True
    return False


def _event_dup(new_event, old_event):
    """事件级重复：同一事件且新条金额不大于已存条的最大金额。
    新条金额更大时不算重复——累计 supersede 当日（如宁德 68 亿
    累计 supersede 当日 7 亿），放行；金额都缺失时按重复算。"""
    if not same_event(new_event, old_event):
        return False
    new_amounts = new_event.get("amounts_yuan") or []
    old_amounts = old_event.get("amounts_yuan") or []
    if new_amounts and old_amounts:
        return max(new_amounts) <= max(old_amounts)
    return True


def matched_keyword(title, grades):
    """返回标题命中的第一个分级词（紧急优先），用于事件归属与回购分级。"""
    for term in grades.get("emergency", []):
        if term and term in title:
            return term
    for term in grades.get("important", []):
        if term and term in title:
            return term
    return None


def grade_buyback(event, market_cap_yuan, buyback_cfg):
    """回购按市值比例分级（用户 2026-12-04 定）：比例 >= 0.2% 或
    金额 > 5 亿元即 important，否则 routine。比例优先用公告自带
    的占总股本%，没有才用金额 / 总市值算；算不出比例且金额也不
    达标时 routine——推不了大小的回购不推。"""
    ratio_threshold = buyback_cfg.get("ratio_threshold",
                                      BUYBACK_RATIO_DEFAULT)
    amount_threshold = buyback_cfg.get("amount_threshold_yuan",
                                       BUYBACK_AMOUNT_YUAN_DEFAULT)
    amounts = event.get("amounts_yuan") or []
    max_amount = max(amounts) if amounts else None
    ratio = event.get("pct")
    if ratio is None and max_amount is not None and market_cap_yuan:
        ratio = max_amount / market_cap_yuan
    if ratio is not None and ratio >= ratio_threshold:
        return "important"
    if max_amount is not None and max_amount > amount_threshold:
        return "important"
    return "routine"


def grade_title(title, grades):
    """规则分级：标题含紧急词 -> emergency，含重要词 -> important，否则 routine。"""
    for term in grades.get("emergency", []):
        if term and term in title:
            return "emergency"
    for term in grades.get("important", []):
        if term and term in title:
            return "important"
    return "routine"


def _code_of(symbol):
    if symbol.endswith((".SS", ".SZ")):
        return symbol[:-3]
    if symbol.endswith(".HK"):
        return symbol[:-3]
    return symbol


def match_item(item, symbols_cfg, keyword_groups):
    """匹配一条新闻/公告。返回 (symbol, via, group)，symbol='' 表示行业项，
    via 为 code/name/keyword/None（None = 与 watchlist 无关，丢弃）。"""
    text = f"{item.get('title', '')} {item.get('content', '')}"
    title = item.get("title", "")
    for symbol, cfg in symbols_cfg.items():
        code = _code_of(symbol)
        if code and re.search(rf"(?<!\d){re.escape(code)}(?!\d)", title):
            return symbol, "code", None
        name = cfg.get("name", "")
        if name and name.lower() in title.lower():
            return symbol, "name", None
        if not symbol.endswith((".SS", ".SZ", ".HK")) and symbol.lower() \
                in title.lower():
            return symbol, "code", None
    for group in keyword_groups:
        for kw in group.get("keywords", []):
            if kw and kw in text:
                return "", "keyword", group.get("group", "")
    return None, None, None


def _normalize(title):
    drop = string.punctuation + "，。、；：！？《》「」『』【】()（） \t"
    return "".join(ch for ch in title if ch not in drop).lower()


def is_dup(conn, symbol, title, now, event=None, grades=None):
    """同标的 24 小时内标题相似即判重复；传 event 时再加事件级判断
    （见 _event_dup）。账本只存标题，故已存条的事件要素从标题 +
    记录时间重建（无日期时用记录日兜底）；已存条的分级词按 grades
    重算——绝不能直接沿用新条的词（否则停牌旧条会被当成回购）。"""
    since = (now - timedelta(hours=DEDUP_HOURS)).isoformat()
    rows = conn.execute(
        "SELECT title, ts FROM sentinel_items WHERE symbol = ? AND ts >= ?",
        (symbol, since)).fetchall()
    norm = _normalize(title)
    for old_title, old_ts in rows:
        old_norm = _normalize(old_title)
        if norm and norm == old_norm:
            return True
        if norm and old_norm and difflib.SequenceMatcher(
                None, norm, old_norm).ratio() >= SIMILARITY:
            return True
        if event is not None:
            old_dt = datetime.fromisoformat(old_ts)
            old_event = parse_event(old_title, "", old_dt)
            old_event["symbol"] = symbol
            if grades:
                old_event["keyword"] = matched_keyword(old_title, grades)
            elif event.get("keyword") and event["keyword"] in old_title:
                old_event["keyword"] = event["keyword"]
            else:
                old_event["keyword"] = None
            if old_event["date"] is None:
                old_event["date"] = old_dt.date()
            if _event_dup(event, old_event):
                return True
    return False


def summarize(item, llm_call):
    """重要项摘要（≤100 字）。LLM 失败时调用方改推标题原文，不编造。
    模型有时返回 {"summary": "..."} 形式的 JSON——解析后只取 summary
    文本，不把花括号原样推到群里（2026-12-03 截图所见）。"""
    prompt = (f"用不超过 100 字摘要这条新闻，只讲事实，不推测：\n"
              f"标题：{item.get('title', '')}\n"
              f"内容：{item.get('content', '')[:500]}")
    text, _usage, cost = llm_call(llm_mod.SYSTEM_PROMPT, prompt, 500)
    cleaned = llm_mod.strip_fence(text).strip()
    try:
        parsed = json.loads(cleaned)
        if isinstance(parsed, dict) and isinstance(
                parsed.get("summary"), str):
            cleaned = parsed["summary"].strip()
    except (ValueError, TypeError):
        pass
    return cleaned, cost


def process_items(conn, config, items, now, push_fn=None, llm_call=None,
                  market_caps=None, collect=None):
    """处理一批已抓取项：匹配 -> 分级 -> 去重 -> 记账 -> 分级推送。
    返回计数字典。push_fn(config, title, content, dry_run) 缺省走 push 模块。
    collect 为列表时，重要项不立即推、改 append 到 collect（调用方在
    整轮结束时合并成一条摘要推）；collect 为 None 时保持旧行为（逐条
    立即推），供直接调用与旧测试使用。market_caps 为 {code6: 总市值
    （元）}，供回购比例分级；不传时回购按旧规则算 important。"""
    symbols_cfg = config.get("thresholds", {}).get("symbols", {})
    groups = config.get("sentinel", {}).get("industry_keywords", [])
    grades = config.get("sentinel", {}).get("grades", {})
    buyback_cfg = config.get("sentinel", {}).get("buyback") or {}
    push = push_fn or push_mod.send_alert
    counts = {"matched": 0, "pushed_emergency": 0, "pushed_important": 0,
              "ledger_only": 0, "skipped_unmatched": 0, "skipped_dup": 0}
    ts = now.isoformat()
    # 第一阶段：匹配 + 分级（不写账本），按“紧急优先、金额从大到小”
    # 排——同一事件金额最大者先行，去重时先到先得，留下的就是
    # 累计 / 上限那条。
    parsed = []
    for item in items:
        symbol, _via, group = match_item(item, symbols_cfg, groups)
        if symbol is None:
            counts["skipped_unmatched"] += 1
            continue
        title = item.get("title", "")
        if group:
            title = f"[行业] {title}"
        keyword = matched_keyword(title, grades)
        event = parse_event(title, item.get("content", ""), now)
        event["symbol"] = symbol
        event["keyword"] = keyword
        if event["date"] is None:
            event["date"] = now.date()
        grade = grade_title(title, grades)
        ratio = None
        if grade == "important" and keyword == BUYBACK_KEYWORD \
                and buyback_cfg and symbol:
            cap = (market_caps or {}).get(_code_of(symbol))
            grade = grade_buyback(event, cap, buyback_cfg)
            ratio = event.get("pct")
            if ratio is None and event.get("amounts_yuan") and cap:
                ratio = max(event["amounts_yuan"]) / cap
        amount = max(event.get("amounts_yuan") or [0])
        parsed.append((0 if grade == "emergency" else 1, -amount,
                       item, symbol, title, grade, event, ratio))
    parsed.sort(key=lambda t: (t[0], t[1]))
    # 第二阶段：去重 -> 记账 -> 推送 / 收集
    for _prio, _neg_amount, item, symbol, title, grade, event, ratio in parsed:
        if is_dup(conn, symbol, title, now, event=event, grades=grades):
            counts["skipped_dup"] += 1
            continue
        row_id = ledger_mod.record_sentinel(
            conn, ts, symbol, item.get("source", ""), title, grade,
            item.get("url", ""), pushed=0)
        counts["matched"] += 1
        if grade == "emergency":
            push(config, f"哨兵紧急：{title}",
                 f"来源：{item.get('source', '')} {item.get('url', '')}",
                 dry_run=False, level="emergency")
            ledger_mod.mark_sentinel_pushed(conn, row_id)
            counts["pushed_emergency"] += 1
        elif grade == "important":
            if collect is not None:
                collect.append({"symbol": symbol, "title": title,
                                "source": item.get("source", ""),
                                "url": item.get("url", ""), "event": event,
                                "ratio": ratio, "row_id": row_id,
                                "item": item})
                counts["pushed_important"] += 1
            else:
                content = (f"来源：{item.get('source', '')} "
                           f"{item.get('url', '')}")
                if llm_call is not None:
                    allowed, _r = budget_mod.check_summary(conn, config, now)
                    if allowed:
                        try:
                            summary, cost = summarize(item, llm_call)
                            budget_mod.record_llm_cost(conn, now,
                                                       llm_mod.MODEL, cost)
                            content = f"{summary}\n{content}"
                        except Exception:  # noqa: BLE001 - 摘要失败改推标题原文
                            pass
                push(config, f"哨兵重要：{title}", content, dry_run=False,
                     level="regular")
                ledger_mod.mark_sentinel_pushed(conn, row_id)
                counts["pushed_important"] += 1
        else:
            counts["ledger_only"] += 1
    return counts


def push_digest(config, digest_items, now, push_fn, llm_call, conn,
                ledger_only=0):
    """把一轮的重要项合并成一条摘要推（用户 2026-12-04 定：同一轮次
    合并，摘要给前五条；不同轮次间隔远超一分钟，分开推）。按比例
    从大到小排（无比例的排后面、保持抓取顺序）；前 5 条配 LLM 摘要，
    其余只留标题和链接。无重要项时不推。返回推出的条数。"""
    if not digest_items:
        return 0
    ordered = sorted(
        digest_items,
        key=lambda d: (d.get("ratio") is None, -(d.get("ratio") or 0)))
    for entry in ordered[:5]:
        entry["summary"] = ""
        if llm_call is not None:
            allowed, _r = budget_mod.check_summary(conn, config, now)
            if allowed:
                try:
                    summary, cost = summarize(entry["item"], llm_call)
                    budget_mod.record_llm_cost(conn, now, llm_mod.MODEL,
                                               cost)
                    entry["summary"] = summary
                except Exception:  # noqa: BLE001 - 摘要失败则该条只留标题
                    pass
    stamp = now.strftime("%m月%d日 %H:%M")
    title = f"哨兵重要摘要 {stamp} · 共{len(ordered)}条"
    lines = []
    for i, entry in enumerate(ordered, 1):
        code = _code_of(entry["symbol"]) if entry["symbol"] else "行业"
        lines.append(f"{i}. [{code}] {entry['title']}")
        if entry.get("summary"):
            lines.append(f"   摘要：{entry['summary']}")
        lines.append(f"   来源：{entry['source']} {entry['url']}")
    if ledger_only:
        lines.append(f"（另有 {ledger_only} 条只记账）")
    push_fn(config, title, "\n".join(lines), dry_run=False, level="regular")
    for entry in ordered:
        ledger_mod.mark_sentinel_pushed(conn, entry["row_id"])
    return len(ordered)


def fetch_market_caps(codes):
    """取 A 股总市值（元），供回购比例分级。AkShare 东财全市场快照
    一次取回；失败再试腾讯分批行情（总市值字段）；都失败返回 {}——
    比例算不出时只用金额规则和公告自带的占总股本%，不编造市值。"""
    caps = {}
    try:
        import akshare as ak
        df = ak.stock_zh_a_spot_em()
        for _, row in df.iterrows():
            code = str(row.get("代码", "")).strip()
            mc = row.get("总市值")
            if code and mc is not None and float(mc) > 0:
                caps[code] = float(mc)
    except Exception:  # noqa: BLE001 - 快照失败走腾讯兜底
        caps = {}
    missing = [c for c in codes if c not in caps]
    if missing:
        try:
            import urllib.request
            qs = ",".join(
                f"sz{c}" if c.startswith(("0", "3")) else f"sh{c}"
                for c in missing)
            with urllib.request.urlopen(
                    f"http://qt.gtimg.cn/q={qs}", timeout=15) as resp:
                body = resp.read().decode("gbk", errors="ignore")
            for line in body.splitlines():
                fields = line.split("~")
                if len(fields) < 46:
                    continue
                code = fields[2]
                try:
                    mc_yi = float(fields[45])
                except (ValueError, IndexError):
                    continue
                if code and mc_yi > 0:
                    caps[code] = mc_yi * 1e8
        except Exception:  # noqa: BLE001 - 兜底失败即无市值
            pass
    return {c: caps[c] for c in codes if c in caps}


# ---------------- 抓取层（AkShare，可降级） ----------------

def _pick_row(row, *keywords):
    """在 DataFrame 行里按列名关键字 defensively 取值；取不到返回 ''。"""
    for col in row.index:
        for kw in keywords:
            if kw in str(col):
                val = row[col]
                return "" if val is None else str(val)
    return ""


def _rows_to_items(df, source):
    items = []
    for _, row in df.iterrows():
        title = _pick_row(row, "标题", "title")
        if not title:
            continue
        items.append({
            "title": title,
            "content": _pick_row(row, "内容", "摘要", "content"),
            "url": _pick_row(row, "链接", "url", "地址"),
            "source": source,
        })
    return items


def fetch_all(symbol, date_str):
    """合成抓取：东财新闻 + 当日公告，返回 (items, status)。

    任一源 ok 即 ok；两源都失败才返回失败状态（不造假条目）。
    非 A/港股（无 .SS/.SZ/.HK 后缀）不在 AkShare 覆盖范围，返回
    not_applicable——调用方不把它记为失败，否则美股/外汇/指数标的
    两天后会误触发一堆数据源告警。
    """
    if not symbol.endswith((".SS", ".SZ", ".HK")):
        return [], "not_applicable"
    code6 = _code_of(symbol)
    items, statuses = [], []
    news, st1 = fetch_akshare_news(code6)
    items.extend(news)
    statuses.append(st1)
    notices, st2 = fetch_akshare_notices(code6, date_str)
    items.extend(notices)
    statuses.append(st2)
    if "ok" in statuses:
        return items, "ok"
    return [], "; ".join(statuses)


def fetch_akshare_news(code6):
    """东财个股新闻（AkShare stock_news_em）。返回 (items, status)。
    本环境实测超时 -> status 为 unavailable，items 为空，不造假。"""
    try:
        import akshare as ak
        df = ak.stock_news_em(symbol=code6)
        return _rows_to_items(df, "akshare/东财新闻"), "ok"
    except Exception as e:  # noqa: BLE001
        return [], f"unavailable: {e}"


def fetch_akshare_notices(code6, date_str):
    """个股公告（AkShare stock_notice_report，date 取 YYYYMMDD）。
    参数语义未 live 验证过，任何失败都降级为 unavailable。"""
    try:
        import akshare as ak
        df = ak.stock_notice_report(symbol=code6, date=date_str)
        return _rows_to_items(df, "akshare/公告"), "ok"
    except Exception as e:  # noqa: BLE001
        return [], f"unavailable: {e}"


def load_source_status(path):
    if os.path.exists(path):
        try:
            with open(path, encoding="utf-8") as f:
                return json.load(f)
        except Exception:  # noqa: BLE001
            return {}
    return {}


def save_source_status(path, status):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(status, f, ensure_ascii=False, indent=2)


def run_sentinel(conn, config, now, push_fn=None, llm_call=None,
                 fetch_fn=None, status_path=None, market_caps=None):
    """跑一轮哨兵：抓取（可注入 mock）-> 处理 -> 摘要推送 -> 源状态跟踪。
    源连续 2 天失败触发一次告警（之后不再重复告警，直到恢复）。
    market_caps 为 {code6: 总市值（元）}，测试注入用；为 None 时
    一轮取一次（配置了回购分级才取）。返回 {"counts": ..., "sources": ...}。"""
    push = push_fn or push_mod.send_alert
    if fetch_fn is None:
        # 未接抓取函数时不跑抓取（调用方显式传 fetch_fn 才抓取），
        # 绝不能把"没抓"记成"抓取失败"，否则次日即误触发 2 天告警。
        return {"counts": {"matched": 0, "pushed_emergency": 0,
                           "pushed_important": 0, "ledger_only": 0,
                           "skipped_unmatched": 0, "skipped_dup": 0,
                           "pushed_digest": 0},
                "sources": {}}
    symbols_cfg = config.get("thresholds", {}).get("symbols", {})
    status = load_source_status(status_path) if status_path else {}
    today = now.strftime("%Y-%m-%d")
    all_counts = {"matched": 0, "pushed_emergency": 0, "pushed_important": 0,
                  "ledger_only": 0, "skipped_unmatched": 0, "skipped_dup": 0,
                  "pushed_digest": 0}
    digest_items = []
    if market_caps is None:
        buyback_cfg = config.get("sentinel", {}).get("buyback") or {}
        if buyback_cfg:
            codes = [_code_of(s) for s in symbols_cfg
                     if s.endswith((".SS", ".SZ"))]
            market_caps = fetch_market_caps(codes) if codes else {}
        else:
            market_caps = {}
    for symbol in symbols_cfg:
        items, src_status = fetch_fn(symbol)
        if src_status == "not_applicable":
            # 不在抓取覆盖范围（非 A/港股），既不记失败也不告警
            continue
        st = status.get(symbol, {"fail_days": 0, "alerted": False,
                                 "last_seen": ""})
        if src_status == "ok":
            st = {"fail_days": 0, "alerted": False, "last_seen": today}
        else:
            if st.get("last_seen") != today:
                st["fail_days"] = st.get("fail_days", 0) + 1
                st["last_seen"] = today
            if st["fail_days"] >= 2 and not st.get("alerted"):
                push(config, f"哨兵数据源告警：{symbol}",
                     f"抓取连续 {st['fail_days']} 天失败：{src_status}",
                     dry_run=False)
                st["alerted"] = True
        status[symbol] = st
        counts = process_items(conn, config, items, now, push_fn=push,
                               llm_call=llm_call, market_caps=market_caps,
                               collect=digest_items)
        for key, val in counts.items():
            all_counts[key] += val
    if digest_items:
        n = push_digest(config, digest_items, now, push, llm_call, conn,
                        ledger_only=all_counts["ledger_only"])
        if n:
            all_counts["pushed_digest"] += 1
    if status_path:
        save_source_status(status_path, status)
    return {"counts": all_counts,
            "sources": {s: ("ok" if v.get("fail_days", 0) == 0 else "fail")
                        for s, v in status.items()}}


def _dry_run_push(config, title, content, dry_run=False, level="regular"):
    """dry-run 用的推送桩：走 send_alert 的 dry-run 路径，只返回 payload，
    不真发。"""
    return push_mod.send_alert(config, title, content, dry_run=True,
                               level=level)


def main():
    """哨兵 CLI（单次循环，供定时任务调用）。

    用法：python3 services/sentinel.py [--config ...] [--db ...]
              [--symbols 300750.SZ,600519.SS] [--dry-run]
    dry-run：只记账本、不真推、不调 LLM 做摘要（省成本）。
    源状态文件 sentinel_sources.json 与账本同目录，一起回写（见 workflow）。
    """
    parser = argparse.ArgumentParser(description="新闻哨兵（单次循环）")
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    parser.add_argument("--config", default=os.path.join(root, "config.yaml"))
    parser.add_argument("--db", default=os.path.join(root, "data",
                                                     "ledger.db"))
    parser.add_argument("--symbols", default="",
                        help="逗号分隔的子集，用于测试；缺省全量")
    parser.add_argument("--dry-run", action="store_true",
                        help="只记账本、不真推、不调 LLM 做摘要")
    args = parser.parse_args()
    with open(args.config, encoding="utf-8") as f:
        config = yaml.safe_load(f)
    symbols = [s.strip() for s in args.symbols.split(",") if s.strip()]
    if symbols:
        import copy
        config = copy.deepcopy(config)
        all_syms = config.get("thresholds", {}).get("symbols", {})
        config["thresholds"]["symbols"] = {
            s: all_syms[s] for s in symbols if s in all_syms}
    os.makedirs(os.path.dirname(args.db), exist_ok=True)
    conn = ledger_mod.init_db(args.db)
    now = datetime.now(BEIJING)
    date_str = now.strftime("%Y%m%d")
    status_path = os.path.join(os.path.dirname(args.db),
                               "sentinel_sources.json")
    res = run_sentinel(
        conn, config, now,
        push_fn=_dry_run_push if args.dry_run else None,
        llm_call=None if args.dry_run else llm_mod.call_qwen,
        fetch_fn=lambda symbol: fetch_all(symbol, date_str),
        status_path=status_path)
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())

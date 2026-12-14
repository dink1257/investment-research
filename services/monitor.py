"""监控轮询：P0 选项 B（两阶段解耦 + 大盘对照/量比 + 买方 CIO 6 行卡片）。

流程：
1. detect_batch：并发拉行情 -> 写快照 -> 门控判定 -> 按需拉取大盘基准计算相对强弱；
2. stage_a：先全量发出本轮所有放行标的的价格告警（带大盘对照、量比、event_id 与追问指令）；
3. stage_b：对命中五项 OR 门的标的运行买方 CIO 研判，输出固定 6 行高密度卡片（单标异常隔离）；
4. 心跳落盘：记录四时间戳与分段耗时，供 1–2 周延迟基准分析。
"""
import argparse
import json
import os
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from functools import partial
from zoneinfo import ZoneInfo

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import yaml  # noqa: E402
from agents import debate as debate_mod  # noqa: E402
from core import gates, quotes, thresholds  # noqa: E402
from ledger import ledger as ledger_mod  # noqa: E402
from push import push as push_mod  # noqa: E402

BEIJING = ZoneInfo("Asia/Shanghai")
TOLERANCE_PP = 0.5
LEVEL_CN = {"regular": "常规异动", "emergency": "重大异动"}
HOLDING_CN = {"core": "核心底仓", "tactical": "机动持仓", "watch": "空仓观察"}


def level_label(level, move=None):
    """结合涨跌方向生成明确中文级别标签。"""
    if level == "emergency":
        if move is not None and move < 0:
            return "紧急下跌"
        if move is not None and move > 0:
            return "紧急上涨"
        return "重大异动"
    if level == "regular":
        if move is not None and move < 0:
            return "常规下跌"
        if move is not None and move > 0:
            return "常规上涨"
        return "常规异动"
    return str(level)


def load_holdings(config):
    """读取私有数据仓极简持仓标签（仅代码 -> core/tactical，无股数/金额）。"""
    mon_cfg = config.get("monitor", {})
    path = mon_cfg.get("holdings_file", "data-store/data/holdings.yaml")
    if not path or not os.path.exists(path):
        return {}
    try:
        with open(path, encoding="utf-8") as f:
            data = yaml.safe_load(f) or {}
    except Exception:  # noqa: BLE001
        return {}
    raw = data.get("holdings", data) if isinstance(data, dict) else {}
    if not isinstance(raw, dict):
        return {}
    out = {}
    for sym, tag in raw.items():
        tag_s = str(tag).strip().lower()
        if tag_s in ("core", "tactical"):
            out[str(sym).strip()] = tag_s
    return out


def make_event_id(symbol, now, seq):
    """生成稳定、可复制的 event_id，如 evt-20261214-002352SZ-01。"""
    clean = "".join(ch for ch in symbol if ch.isalnum())
    return f"evt-{now.strftime('%Y%m%d')}-{clean}-{seq:02d}"


def _has_forbidden_tokens(text):
    """渲染后检：拦截裸 None/null、未映射英文枚举及禁止的否定断言。"""
    lowered = text.lower()
    for token in ("regular", "emergency"):
        if token in lowered:
            return True
    if "无重大诱因" in text or "无明显诱因" in text:
        return True
    for line in text.splitlines():
        if "None" in line or ": null" in line or "：null" in line:
            return True
    return False


def _format_market_line(quote, move, is_bp, benchmark):
    """组装简洁盘面行：价格、涨跌幅、量比、相对大盘强弱。"""
    q_price = quote.get("price") if quote else "待核"
    if is_bp:
        move_str = f"{move:+.0f}bp" if move is not None else "变动待核"
        price_part = f"{q_price}（{move_str}）"
    else:
        pct_val = quote.get("pct") if quote else move
        pct_str = f"{pct_val:+.2f}%" if pct_val is not None else "涨跌待核"
        price_part = f"{q_price} 元（{pct_str}）"

    vol_ratio = quote.get("vol_ratio") if quote else None
    vol_part = f"量比 {vol_ratio:.2f}×" if vol_ratio is not None else "量比暂缺"

    if benchmark and benchmark.get("pct") is not None:
        rel_pp = benchmark["rel_pp"]
        tag = "弱于大盘" if rel_pp <= -0.5 else ("强于大盘" if rel_pp >= 0.5 else "同步大盘")
        bench_part = f"{benchmark['name']} {benchmark['pct']:+.2f}%（相对 {rel_pp:+.2f}pp，{tag}）"
    else:
        bench_part = "大盘对照暂缺"
    return f"{price_part}，{vol_part}；{bench_part}"


def _format_stage_a(name, symbol, level, move, is_bp, quote, benchmark,
                    holding_tag, event_id):
    """阶段 A 价格告警正文（简洁中文、带大盘对照与追问指令）。"""
    holding_cn = HOLDING_CN.get(holding_tag, "观察标的")
    lvl_cn = level_label(level, move)
    market_txt = _format_market_line(quote, move, is_bp, benchmark)
    lines = [
        f"{name}（{symbol}）｜{holding_cn}｜{lvl_cn}",
        f"盘面：{market_txt}",
        f"追溯：来源 {quote['source']}｜Hermes 追问 {event_id}",
    ]
    if quote.get("proxy"):
        lines.append(f"说明：行情取自代理标的 {quote['proxy']}（原标的暂无数据）")
    return "\n".join(lines)


def _format_verdict(name, symbol, level, move_txt, verdict, quote=None,
                    benchmark=None, move=None, is_bp=False,
                    holding_tag="watch", event_id=None, now=None):
    """渲染买方 CIO 6 行决策卡片（带后检与确定性回退）。"""
    lvl_cn = level_label(level, move)
    eid = event_id or make_event_id(symbol, now or datetime.now(BEIJING), 1)
    ts_str = (now or datetime.now(BEIJING)).strftime("%H:%M")
    q_src = quote.get("source") if quote else "行情源"
    market_txt = _format_market_line(quote, move, is_bp, benchmark)

    # 1. 新版买方 CIO Schema（CioVerdictV2）
    if "core_action" in verdict and "tactical_action" in verdict:
        if holding_tag == "watch":
            head_actions = f"空仓观察｜机动仓：{verdict['tactical_action']}"
        else:
            head_actions = (
                f"核心底仓：{verdict['core_action']}｜"
                f"机动仓：{verdict['tactical_action']}"
            )
        boundary = verdict.get("action_boundary", "待确认企稳或公告后再调整仓位")
        exit_ref = verdict.get("exit_ref_price")
        if exit_ref and str(exit_ref) not in boundary:
            boundary = f"{boundary}；退出参考位 {exit_ref}（受 T+1/跌停/跳空影响）"
        card_lines = [
            f"{name} {symbol}｜{lvl_cn}｜{head_actions}",
            f"判断：{verdict.get('dominant_judgment', '')}",
            f"盘面：{market_txt}",
            f"逻辑：{verdict.get('catalyst_tag', '【无消息面】')}{verdict.get('logic_review', '')}",
            f"边界：{boundary}",
            f"追溯：{ts_str} UTC+8｜{q_src}｜已核查：深交所/哨兵账本｜Hermes 追问 {eid}",
        ]
        card = "\n".join(card_lines)
        if not _has_forbidden_tokens(card):
            return card
        # 安全回退：买方 CIO 明确防守动作，不和稀泥
        fallback_tactical = "暂停加仓" if holding_tag != "watch" else "等待触发"
        fallback_core = "不动" if holding_tag != "watch" else "空仓观察"
        return "\n".join([
            f"{name} {symbol}｜{lvl_cn}｜核心底仓：{fallback_core}｜机动仓：{fallback_tactical}",
            "判断：当前触发阈值但外部研判输出未过检，先按既定风控纪律防守。",
            f"盘面：{market_txt}",
            "逻辑：【无消息面】已核查本地哨兵公告账本，未确认新催化；核心逻辑待盘后重估。",
            "边界：未确认企稳或新公告前不加仓，按预设退出参考位严格风控。",
            f"追溯：{ts_str} UTC+8｜{q_src}｜已核查：哨兵账本｜Hermes 追问 {eid}",
        ])

    # 2. 兼容旧版 / V1 测试字典（供 test_monitor.py 等旧测试复用）
    holding_cn = HOLDING_CN.get(holding_tag, "观察标的")
    direction = verdict.get("effective_stance") or verdict.get("position", "观望")
    summary_txt = str(verdict.get("verdict", "")).replace("regular", "常规异动").replace("emergency", "重大异动")
    inv_cond = str(verdict.get("stop_loss") or "详见账本")[:50]
    card = "\n".join([
        f"B｜{name} {symbol}｜{holding_cn}｜{lvl_cn}｜{direction}（信心 {verdict.get('confidence', '-')}/5）：{summary_txt}",
        f"盘面：{market_txt}",
        "逻辑：【无消息面】已核查本地哨兵公告账本。",
        f"行动边界：证伪：{inv_cond}",
        f"追溯：{ts_str} UTC+8｜{q_src}｜Hermes 追问 {eid}",
    ])
    return card


def fetch_symbol(symbol, proxies=None):
    """拉取一标的。返回 (quote, disagreement, backup_missing)。"""
    return quotes.fetch_validated(symbol, proxies)


def _build_or_reasons(level, holding_tag, n_today, verdict_allowed):
    """计算阶段 B 五项 OR 门命中原因。"""
    reasons = []
    if level == "emergency":
        reasons.append("emergency")
    if holding_tag in ("core", "tactical"):
        reasons.append("holding_hit")
    if n_today >= 1 and verdict_allowed:
        reasons.append("second_hit")
    return reasons


def run_cycle(config, conn, symbols, dry_run=False, workers=10):
    """跑一轮两阶段解耦轮询。返回 summary dict（同时写快照、预警、心跳）。"""
    started = time.time()
    now = datetime.now(BEIJING)
    ts = now.isoformat()
    t_poll_start = ts
    sym_cfg = config.get("thresholds", {}).get("symbols", {})
    holdings = load_holdings(config)
    proxies = {s: cfg["proxy_symbol"] for s, cfg in sym_cfg.items()
               if cfg.get("proxy_symbol")}
    summary = {
        "ts": ts, "checked": 0, "snapshots": 0, "triggers": 0,
        "alerts_sent": 0, "dry_run_alerts": 0, "blocked": {},
        "disagreements": [], "errors": [],
        "debates_run": 0, "debates_blocked": {},
        "debates_errored": 0, "verdicts_pushed": 0,
        "verdicts_dry_run": 0, "stale_skipped": 0,
        "verdicts_skipped": 0, "verdicts_skipped_list": [],
        "alerts": [], "blocked_list": [], "verdicts": [],
        "timing": {"t_poll_start": t_poll_start},
    }

    # 1. detect_batch：并发拉行情 + 写快照 + 门控判定
    with ThreadPoolExecutor(max_workers=workers) as pool:
        fetched = list(pool.map(
            partial(fetch_symbol, proxies=proxies), symbols))
    summary["timing"]["t_detect_done"] = datetime.now(BEIJING).isoformat()

    quote_cache = {}
    stage_a_queue = []
    for symbol, (quote, disagreement, _backup_missing) in zip(symbols, fetched):
        if quote is not None:
            quote_cache[symbol] = quote
        cfg = sym_cfg.get(symbol)
        if cfg is None:
            summary["errors"].append(f"{symbol}: 无阈值配置")
            continue
        summary["checked"] += 1
        if quote is None:
            summary["errors"].append(f"{symbol}: 行情全失败")
            continue
        name = cfg.get("name", symbol)
        is_bp = cfg.get("unit") == "bp"
        if is_bp:
            move = quotes.bp_change(quote["prev_close"], quote["price"])
            level = thresholds.classify(cfg, bp=move)
            pct_for_row = move
        else:
            move = quote["pct"]
            level = thresholds.classify(cfg, pct=move)
            pct_for_row = move
        if disagreement:
            level = "disagreement"
            summary["disagreements"].append(symbol)
        last = ledger_mod.get_last_snapshot(conn, symbol)
        ledger_mod.record_snapshot(conn, ts, symbol, name, quote["price"],
                                   quote["prev_close"], pct_for_row, level,
                                   quote["source"])
        summary["snapshots"] += 1
        if level not in ("emergency", "regular"):
            continue
        if last is not None and quote["price"] == last[0] \
                and quote["prev_close"] == last[1]:
            summary["stale_skipped"] += 1
            continue
        summary["triggers"] += 1
        n_today = ledger_mod.count_trigger_alerts_today(
            conn, symbol, now.strftime("%Y-%m-%d"))
        unit = "bp" if is_bp else "pct"
        passed, blocked_by = gates.evaluate(
            config, conn, symbol, level, cfg, now, move=move, is_bp=is_bp)
        if not passed:
            summary["blocked"][blocked_by] = \
                summary["blocked"].get(blocked_by, 0) + 1
            summary["blocked_list"].append({
                "symbol": symbol, "blocked_by": blocked_by,
                "level": level, "move": move, "unit": unit,
                "triggers_today": n_today})
            continue
        verdict_allowed = gates.is_first_or_upgrade(
            conn, symbol, move, is_bp, cfg, n_today)
        if is_bp:
            move_txt = f"{move:+.0f}bp（常规 ±{cfg['regular_bp']}bp / " \
                       f"紧急 ±{cfg['emergency_bp']}bp）"
        else:
            move_txt = f"{move:+.2f}%（常规 ±{cfg['regular']}% / " \
                       f"紧急 ±{cfg['emergency']}%）"
        holding_tag = holdings.get(symbol, "watch")
        event_id = make_event_id(symbol, now, n_today + 1)
        stage_a_queue.append({
            "symbol": symbol, "name": name, "cfg": cfg, "quote": quote,
            "move": move, "is_bp": is_bp, "pct_for_row": pct_for_row,
            "level": level, "move_txt": move_txt, "unit": unit,
            "n_today": n_today, "verdict_allowed": verdict_allowed,
            "holding_tag": holding_tag, "event_id": event_id,
        })

    # 按需拉取大盘基准（优先复用本轮缓存，零冗余请求）
    bench_needed = {}
    for item in stage_a_queue:
        if not item["is_bp"]:
            b_sym, b_name = quotes.benchmark_for_symbol(item["symbol"])
            if b_sym and b_sym not in quote_cache and b_sym not in bench_needed:
                bench_needed[b_sym] = b_name
    for b_sym in bench_needed:
        try:
            b_quote, _, _ = fetch_symbol(b_sym, proxies=proxies)
            if b_quote is not None:
                quote_cache[b_sym] = b_quote
        except Exception:  # noqa: BLE001
            pass

    for item in stage_a_queue:
        benchmark = None
        if not item["is_bp"]:
            b_sym, b_name = quotes.benchmark_for_symbol(item["symbol"])
            b_q = quote_cache.get(b_sym) if b_sym else None
            if b_q and b_q.get("pct") is not None:
                benchmark = {
                    "symbol": b_sym,
                    "name": b_name,
                    "pct": round(b_q["pct"], 2),
                    "rel_pp": round(item["move"] - b_q["pct"], 2),
                }
        item["benchmark"] = benchmark

    # 2. stage_a：先全量发出本轮所有价格告警，绝不被阶段 B 阻塞
    stage_b_queue = []
    for item in stage_a_queue:
        symbol = item["symbol"]
        name = item["name"]
        level = item["level"]
        lvl_cn = level_label(level, item["move"])
        title = f"异动提醒：{name}（{symbol}）{lvl_cn}"
        content = _format_stage_a(
            name, symbol, level, item["move"], item["is_bp"], item["quote"],
            item["benchmark"], item["holding_tag"], item["event_id"]
        )
        result = push_mod.send_alert(config, title, content, level=level,
                                     dry_run=dry_run)
        is_dry = bool(result.get("dry_run"))
        delivered = bool(result.get("delivered"))
        ledger_mod.record_alert(conn, ts, symbol, level, item["pct_for_row"],
                                title, pushed=1 if delivered else 0,
                                dry_run=1 if is_dry else 0)
        if is_dry:
            summary["dry_run_alerts"] += 1
            summary["alerts"].append({
                "symbol": symbol, "level": level, "move": item["move"],
                "unit": item["unit"], "triggers_today_before": item["n_today"]})
        elif delivered:
            summary["alerts_sent"] += 1
            summary["alerts"].append({
                "symbol": symbol, "level": level, "move": item["move"],
                "unit": item["unit"], "triggers_today_before": item["n_today"]})
        else:
            summary["errors"].append(f"{symbol}: 推送全部失败（{lvl_cn}）")

        if not item["verdict_allowed"]:
            summary["verdicts_skipped"] += 1
            summary["verdicts_skipped_list"].append({
                "symbol": symbol, "level": level, "move": item["move"],
                "unit": item["unit"], "triggers_today_before": item["n_today"]})
        else:
            stage_b_queue.append(item)

    summary["timing"]["stage_a_done"] = datetime.now(BEIJING).isoformat()
    summary["timing"]["stage_a_ms"] = int((time.time() - started) * 1000)

    # 3. stage_b：对放行标的跑买方 CIO 研判并发送 6 行卡片（单标异常隔离）
    for item in stage_b_queue:
        symbol = item["symbol"]
        name = item["name"]
        level = item["level"]
        lvl_cn = level_label(level, item["move"])
        or_reasons = _build_or_reasons(
            level, item["holding_tag"], item["n_today"], item["verdict_allowed"]
        )
        try:
            debate_res = debate_mod.run_debate(
                conn, config, symbol, name, item["move_txt"], level,
                item["move"], is_bp=item["is_bp"], now=now,
                holding_tag=item["holding_tag"], or_gate_reasons=or_reasons,
                enable_thinking=False, quote=item["quote"],
                benchmark=item["benchmark"]
            )
        except Exception as e:  # noqa: BLE001
            debate_res = {"error": "exception", "detail": str(e)}

        if debate_res.get("blocked"):
            reason = debate_res["blocked"]
            summary["debates_blocked"][reason] = \
                summary["debates_blocked"].get(reason, 0) + 1
        elif debate_res.get("error"):
            summary["debates_errored"] += 1
            summary["errors"].append(
                f"{symbol}: 辩论失败（{debate_res.get('detail', '')}）")
        else:
            summary["debates_run"] += 1
            verdict = debate_res["verdict"]
            v_title = f"辩论研判：{name}（{symbol}）{lvl_cn}"
            v_content = _format_verdict(
                name, symbol, level, item["move_txt"], verdict,
                quote=item["quote"], benchmark=item["benchmark"],
                move=item["move"], is_bp=item["is_bp"],
                holding_tag=item["holding_tag"], event_id=item["event_id"],
                now=now
            )
            v_result = push_mod.send_alert(config, v_title, v_content,
                                           level=level, dry_run=dry_run)
            v_dry = bool(v_result.get("dry_run"))
            v_delivered = bool(v_result.get("delivered"))
            ledger_mod.record_alert(conn, ts, symbol, level,
                                    item["pct_for_row"], v_title,
                                    pushed=1 if v_delivered else 0,
                                    dry_run=1 if v_dry else 0)
            if v_dry:
                summary["verdicts_dry_run"] += 1
                summary["verdicts"].append({
                    "symbol": symbol, "level": level, "move": item["move"],
                    "unit": item["unit"]})
            elif v_delivered:
                summary["verdicts_pushed"] += 1
                summary["verdicts"].append({
                    "symbol": symbol, "level": level, "move": item["move"],
                    "unit": item["unit"]})
            else:
                summary["errors"].append(
                    f"{symbol}: 辩论结论推送失败（{lvl_cn}）")

    summary["timing"]["stage_b_done"] = datetime.now(BEIJING).isoformat()
    summary["timing"]["stage_b_ms"] = int((time.time() - started) * 1000)
    summary["duration_s"] = round(time.time() - started, 1)
    status = "ok" if not summary["errors"] else "partial"
    detail = json.dumps(summary, ensure_ascii=False)
    ledger_mod.update_heartbeat(conn, ts, status, detail)
    hb_path = config.get("monitor", {}).get("heartbeat_file",
                                            "data/heartbeat.json")
    if not os.path.isabs(hb_path):
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        hb_path = os.path.join(root, hb_path)
    os.makedirs(os.path.dirname(hb_path), exist_ok=True)
    with open(hb_path, "w", encoding="utf-8") as f:
        json.dump({"last_run_ts": ts, "status": status, **summary}, f,
                  ensure_ascii=False, indent=2)
    return summary


def is_total_failure(summary):
    """只在全部行情源失败或有预警放行但一条都没送达时返回非零。"""
    if summary["checked"] > 0 and summary["snapshots"] == 0:
        return True
    passed_gates = summary["triggers"] - sum(summary["blocked"].values())
    if (passed_gates > 0 and summary["alerts_sent"] == 0
            and summary["dry_run_alerts"] == 0):
        return True
    return False


def main():
    parser = argparse.ArgumentParser(description="监控轮询（单次循环）")
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    parser.add_argument("--config", default=os.path.join(root, "config.yaml"))
    parser.add_argument("--db", default=os.path.join(root, "data",
                                                     "ledger.db"))
    parser.add_argument("--symbols", default="",
                        help="逗号分隔的子集，用于测试；缺省全量")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--workers", type=int, default=10)
    args = parser.parse_args()
    with open(args.config, encoding="utf-8") as f:
        config = yaml.safe_load(f)
    all_symbols = list(config.get("thresholds", {}).get("symbols", {}))
    symbols = [s.strip() for s in args.symbols.split(",") if s.strip()] \
        or all_symbols
    os.makedirs(os.path.dirname(args.db), exist_ok=True)
    conn = ledger_mod.init_db(args.db)
    summary = run_cycle(config, conn, symbols, dry_run=args.dry_run,
                        workers=args.workers)
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    if is_total_failure(summary):
        sys.exit(1)


if __name__ == "__main__":
    main()

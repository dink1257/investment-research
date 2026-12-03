"""监控轮询：单次循环（供定时任务每 15 分钟调用一次）。

流程：读配置 -> 并行拉行情（A 股双源交叉校验）-> 阈值判定 -> 写快照
-> 触发的过门控链 -> 放行的推送（凭证为空或 dry-run 时只返回 payload）
-> 心跳落盘（heartbeat.json + 账本 heartbeat 行）。

绝不静默：行情全失败、双源不一致都计入心跳 detail，不吞掉。
本次不部署：本文件只跑单次循环，定时调度（Actions cron + watchdog）是部署步骤。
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


def _format_verdict(name, symbol, level, move_txt, verdict):
    """辩论结论写成一条 plain-spoken 推送正文。低信心已在 run_debate 内
    降级为观望，这里如实标出，不藏着。"""
    lines = [
        f"辩论结论：{verdict.get('verdict')}（信心 "
        f"{verdict.get('confidence')}/5）",
        f"方向：{verdict.get('position')}；目标区间："
        f"{verdict.get('target_range')}；止损：{verdict.get('stop_loss')}",
        f"异动：{move_txt}（{level}）",
    ]
    if verdict.get("downgraded"):
        lines.append("已降级为观望（信心≤2，不给方向建议）")
    uncertain = verdict.get("uncertain") or []
    if uncertain:
        lines.append("不确定项：" +
                     "；".join(str(u) for u in uncertain[:3]))
    return "\n".join(lines)


def fetch_symbol(symbol, proxies=None):
    """拉取一标的。返回 (quote, disagreement, backup_missing)。

    A 股走双源：Yahoo 为主、腾讯为备，涨跌幅差 > 0.5pp 即不一致；
    非 A 股走主备链（Yahoo 优先，失败则腾讯——腾讯仅支持 A 股，
    故非 A 股实际只有 Yahoo 一源，失败即 QuoteError）。
    quote 为 None 表示全部行情源失败（调用方计 error，不写快照）。
    proxies 是 {原标的: 代理标的}（取自 config.yaml 的 proxy_symbol）：
    原标的取不到时改拉代理，quote 里带 "proxy" 字段；代理是 A 股时
    同样走双源校验。
    """
    return quotes.fetch_validated(symbol, proxies)


def run_cycle(config, conn, symbols, dry_run=False, workers=10):
    """跑一轮轮询。返回 summary dict（同时写快照、预警、心跳）。"""
    started = time.time()
    now = datetime.now(BEIJING)
    ts = now.isoformat()
    sym_cfg = config.get("thresholds", {}).get("symbols", {})
    proxies = {s: cfg["proxy_symbol"] for s, cfg in sym_cfg.items()
               if cfg.get("proxy_symbol")}
    summary = {"ts": ts, "checked": 0, "snapshots": 0, "triggers": 0,
               "alerts_sent": 0, "dry_run_alerts": 0, "blocked": {},
               "disagreements": [], "errors": [],
               "debates_run": 0, "debates_blocked": {},
               "debates_errored": 0, "verdicts_pushed": 0,
               "verdicts_dry_run": 0, "stale_skipped": 0,
               "verdicts_skipped": 0, "verdicts_skipped_list": [],
               # 逐标的明细（2026-11-21：摘要只有计数，查不出哪几
               # 个标的重复告警）：每轮发了谁、拦了谁、当日第几次。
               "alerts": [], "blocked_list": [], "verdicts": []}
    with ThreadPoolExecutor(max_workers=workers) as pool:
        fetched = list(pool.map(
            partial(fetch_symbol, proxies=proxies), symbols))
    for symbol, (quote, disagreement, backup_missing) in zip(symbols,
                                                             fetched):
        cfg = sym_cfg.get(symbol)
        if cfg is None:
            summary["errors"].append(f"{symbol}: 无阈值配置")
            continue
        summary["checked"] += 1
        if quote is None:
            summary["errors"].append(f"{symbol}: 行情全失败")
            continue
        name = cfg.get("name", symbol)
        if cfg.get("unit") == "bp":
            move = quotes.bp_change(quote["prev_close"], quote["price"])
            level = thresholds.classify(cfg, bp=move)
            pct_for_row = move  # bp 型标的：pct 列存基点变化，见 thresholds.classify
        else:
            move = quote["pct"]
            level = thresholds.classify(cfg, pct=move)
            pct_for_row = move
        if disagreement:
            level = "disagreement"
            summary["disagreements"].append(symbol)
        # 无新数据守卫（2026-11-13 TNX 刷屏根因）：行情与上一轮快照
        # 完全相同（现价、前收都不变）时，没有新信息——即使变动仍越阈值
        # 也不触发。典型场景是美股盘外 ^TNX 等数据冻结，上一日 +11bp
        # 会被每 30 分钟重复报一次。快照照常记，只跳过触发链。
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
        # 逐标的明细：评估时当日已触发次数（门控看到的 n；若账本
        # 丢了前面的触发，这里就是 0，第二次会被当成第一次放行）。
        n_today = ledger_mod.count_trigger_alerts_today(
            conn, symbol, now.strftime("%Y-%m-%d"))
        unit = "bp" if cfg.get("unit") == "bp" else "pct"
        passed, blocked_by = gates.evaluate(
            config, conn, symbol, level, cfg, now, move=move,
            is_bp=(cfg.get("unit") == "bp"))
        if not passed:
            summary["blocked"][blocked_by] = \
                summary["blocked"].get(blocked_by, 0) + 1
            summary["blocked_list"].append({
                "symbol": symbol, "blocked_by": blocked_by,
                "level": level, "move": move, "unit": unit,
                "triggers_today": n_today})
            continue
        # 辩论结论收紧（2026-11-27 用户定）：只在首次触发或合规升级时
        # 推结论；常规重复触发只推异动、不开辩论（也省一次 LLM 调用）。
        # 必须在记本次账本前算：记完后 get_last_trigger_alert 会拿到
        # 本次触发，升级永远算不出来。
        verdict_allowed = gates.is_first_or_upgrade(
            conn, symbol, move, cfg.get("unit") == "bp", cfg, n_today)
        if cfg.get("unit") == "bp":
            move_txt = f"{move:+.0f}bp（常规 ±{cfg['regular_bp']}bp / " \
                       f"紧急 ±{cfg['emergency_bp']}bp）"
        else:
            move_txt = f"{move:+.2f}%（常规 ±{cfg['regular']}% / " \
                       f"紧急 ±{cfg['emergency']}%）"
        title = f"异动提醒：{name}（{symbol}）{level}"
        content = f"现价 {quote['price']}，前收 {quote['prev_close']}，" \
                  f"变动 {move_txt}，来源 {quote['source']}。"
        if quote.get("proxy"):
            content += f"（行情取自代理 {quote['proxy']}，原标的暂无数据）"
        result = push_mod.send_alert(config, title, content, level=level,
                                     dry_run=dry_run)
        is_dry = bool(result.get("dry_run"))
        delivered = bool(result.get("delivered"))
        ledger_mod.record_alert(conn, ts, symbol, level, pct_for_row, title,
                                pushed=1 if delivered else 0,
                                dry_run=1 if is_dry else 0)
        if is_dry:
            summary["dry_run_alerts"] += 1
            summary["alerts"].append({
                "symbol": symbol, "level": level, "move": move,
                "unit": unit, "triggers_today_before": n_today})
        elif delivered:
            summary["alerts_sent"] += 1
            summary["alerts"].append({
                "symbol": symbol, "level": level, "move": move,
                "unit": unit, "triggers_today_before": n_today})
        else:
            summary["errors"].append(f"{symbol}: 推送全部失败（{level}）")
        # 辩论（方案 §3.1 第 5-7 步）：过门控的触发才开辩论；结论写账本
        # （run_debate 内已记）后再分级推送。预算/去重拦截不记 error。
        if not verdict_allowed:
            summary["verdicts_skipped"] += 1
            summary["verdicts_skipped_list"].append({
                "symbol": symbol, "level": level, "move": move,
                "unit": unit, "triggers_today_before": n_today})
            continue
        debate_res = debate_mod.run_debate(
            conn, config, symbol, name, move_txt, level, move,
            is_bp=(cfg.get("unit") == "bp"), now=now)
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
            v_title = f"辩论研判：{name}（{symbol}）{level}"
            v_content = _format_verdict(name, symbol, level, move_txt,
                                        verdict)
            v_result = push_mod.send_alert(config, v_title, v_content,
                                           level=level, dry_run=dry_run)
            v_dry = bool(v_result.get("dry_run"))
            v_delivered = bool(v_result.get("delivered"))
            ledger_mod.record_alert(conn, ts, symbol, level, pct_for_row,
                                    v_title, pushed=1 if v_delivered else 0,
                                    dry_run=1 if v_dry else 0)
            if v_dry:
                summary["verdicts_dry_run"] += 1
                summary["verdicts"].append({
                    "symbol": symbol, "level": level, "move": move,
                    "unit": unit})
            elif v_delivered:
                summary["verdicts_pushed"] += 1
                summary["verdicts"].append({
                    "symbol": symbol, "level": level, "move": move,
                    "unit": unit})
            else:
                summary["errors"].append(
                    f"{symbol}: 辩论结论推送失败（{level}）")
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
    """退出码方案 C（用户 2026-11-08 定）：只在“全部失败”时返回非零。

    全部失败 = 一条行情快照都没写出来（全部行情源失败），
    或有预警放行但一条都没送达（推送全部失败）。
    部分失败仍返回 0，业务细节见心跳（status=partial + detail）。
    dry-run 下放行的预警计 dry_run_alerts，不算推送失败。
    """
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

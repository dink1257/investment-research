"""P0 选项 B 回归测试（无网络、全离线 mock）。

覆盖：
1. 模型白名单门禁；
2. quotes.benchmark_for_symbol 与 Yahoo vol_ratio 计算；
3. CioVerdictV2 强校验、空值/作废文本剥离、禁止“无重大诱因”；
4. 顺丰控股 6 行买方 CIO 卡片渲染（大盘对照、量比、消灭 regular/None/工程噪音）；
5. 缺失量比/大盘对照时的诚实占位；
6. 两阶段解耦（阶段 A 优先 + 大盘缓存复用 + 单标异常隔离 + OR 门）。
"""
import os
import sys
import tempfile
from datetime import datetime
from zoneinfo import ZoneInfo

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from agents import debate as debate_mod  # noqa: E402
from agents import llm as llm_mod  # noqa: E402
from core import quotes as quotes_mod  # noqa: E402
from ledger import ledger as ledger_mod  # noqa: E402
import services.monitor as mon  # noqa: E402

BJ = ZoneInfo("Asia/Shanghai")
NOW = datetime(2026, 12, 14, 10, 18, tzinfo=BJ)


def test_model_whitelist():
    assert llm_mod.validate_model("qwen3.8-flash") == "qwen3.8-flash"
    assert llm_mod.validate_model("deepseek-flash") == "deepseek-flash"
    try:
        llm_mod.validate_model("gpt-unknown-expensive")
        raise AssertionError("非白名单模型未被拦截")
    except ValueError as e:
        assert "白名单" in str(e)


def test_benchmark_and_vol_ratio():
    assert quotes_mod.benchmark_for_symbol("002352.SZ") == ("000300.SS", "沪深300")
    assert quotes_mod.benchmark_for_symbol("0700.HK") == ("^HSI", "恒生指数")
    assert quotes_mod.benchmark_for_symbol("NVDA") == ("^GSPC", "标普500")
    assert quotes_mod.benchmark_for_symbol("BTC-USD") == (None, None)
    chart = {
        "meta": {"currentTradingPeriod": {"regular": {"start": 0, "end": 0}}},
        "indicators": {"quote": [{"volume": [100, 100, 100, 230]}]},
    }
    assert quotes_mod._compute_vol_ratio(chart) == 2.3
    empty_chart = {"meta": {}, "indicators": {"quote": [{"volume": []}]}}
    assert quotes_mod._compute_vol_ratio(empty_chart) is None


def test_cio_verdict_sanitization():
    raw = {
        "core_action": "不动",
        "tactical_action": "先减半，不补仓",
        "dominant_judgment": "资金集中卖出顺丰，个股独弱于大盘",
        "catalyst_tag": "未知标签",
        "logic_review": "近 7 天无重大诱因，回购估值底未破",
        "action_boundary": None,
        "exit_ref_price": "若出现以下任一情况则结论作废：回购下修",
        "uncertain": ["主力资金流向"],
    }
    cleaned = debate_mod._validate(dict(raw))
    assert cleaned["catalyst_tag"] == "【无消息面】"
    assert "无重大诱因" not in cleaned["logic_review"]
    assert cleaned["exit_ref_price"] is None
    assert "作废" in cleaned["action_boundary"]


def test_cio_six_line_card():
    verdict = debate_mod._validate({
        "core_action": "不动",
        "tactical_action": "先减半，不补仓",
        "dominant_judgment": "这不是大盘普跌，而是资金集中卖顺丰；无利空却放量杀跌，必须先防未知风险。",
        "catalyst_tag": "【无消息面】",
        "logic_review": "深交所公告与哨兵账本双查无新披露。回购与分红支撑的中期价值底未破，属筹码层波动而非基本面证伪。",
        "action_boundary": "可卖机动仓先减半（今日新买受 T+1 限制部分明日开盘复核）；放量站回 37.50 元且强于大盘再补回",
        "exit_ref_price": "36.80",
        "uncertain": ["日内主力资金流向"],
    })
    quote = {"price": 37.20, "prev_close": 39.00, "pct": -4.62, "source": "yahoo", "vol_ratio": 2.30}
    bench = {"symbol": "000300.SS", "name": "沪深300", "pct": -0.80, "rel_pp": -3.82}
    card = mon._format_verdict(
        "顺丰控股", "002352.SZ", "emergency",
        "-4.62%（常规 ±2.26% / 紧急 ±4.50%）",
        verdict, quote=quote, benchmark=bench, move=-4.62,
        holding_tag="tactical", event_id="evt-20261214-002352SZ-01", now=NOW,
    )
    lines = card.splitlines()
    assert len(lines) == 6, lines
    assert "regular" not in card.lower() and "emergency" not in card.lower()
    assert "None" not in card and "ms" not in card and "±2.26%" not in card
    assert "紧急下跌｜核心底仓：不动｜机动仓：先减半，不补仓" in lines[0]
    assert "量比 2.30×" in lines[2] and "沪深300 -0.80%（相对 -3.82pp，弱于大盘）" in lines[2]
    assert "退出参考位 36.80" in lines[4]
    assert "Hermes 追问 evt-20261214-002352SZ-01" in lines[5]
    return card


def test_missing_vol_and_benchmark_honest():
    verdict = debate_mod._validate({
        "core_action": "不动",
        "tactical_action": "暂停加仓",
        "dominant_judgment": "个股触发下跌线，先暂停机动仓加仓。",
        "catalyst_tag": "【无消息面】",
        "logic_review": "已核查本地哨兵公告账本，未见新公告。",
        "action_boundary": "未确认企稳前不加仓。",
        "exit_ref_price": None,
        "uncertain": ["量比与大盘对照"],
    })
    quote = {"price": 37.20, "prev_close": 39.00, "pct": -4.62, "source": "tencent", "vol_ratio": None}
    card = mon._format_verdict(
        "顺丰控股", "002352.SZ", "emergency", "-4.62%",
        verdict, quote=quote, benchmark=None, move=-4.62,
        holding_tag="tactical", event_id="evt-20261214-002352SZ-02", now=NOW,
    )
    assert "量比暂缺；大盘对照暂缺" in card
    assert "None" not in card


def test_two_stage_non_blocking_with_benchmark():
    tmp = tempfile.mkdtemp()
    hb = os.path.join(tmp, "heartbeat.json")
    holdings_path = os.path.join(tmp, "holdings.yaml")
    with open(holdings_path, "w", encoding="utf-8") as f:
        f.write("holdings:\n  002352.SZ: tactical\n  600519.SS: core\n")

    cfg = {
        "thresholds": {"symbols": {
            "002352.SZ": {"name": "顺丰控股", "unit": "pct", "regular": 2.26, "emergency": 4.50},
            "600519.SS": {"name": "贵州茅台", "unit": "pct", "regular": 2.0, "emergency": 4.0},
        }},
        "budget": {"monthly_cap": 20, "warn_at": 16, "daily_debate_cap": 8, "dedup_hours": 2},
        "gate_chain": {"order": ["enabled"]},
        "monitor": {"heartbeat_file": hb, "holdings_file": holdings_path},
        "push": {},
    }

    orig_fetch = mon.fetch_symbol
    orig_send = mon.push_mod.send_alert
    orig_debate = mon.debate_mod.run_debate
    pushed_titles = []
    bench_fetch_count = [0]

    def mock_fetch(sym, proxies=None):
        if sym == "000300.SS":
            bench_fetch_count[0] += 1
            return {"symbol": sym, "price": 3968.0, "prev_close": 4000.0, "pct": -0.80, "source": "yahoo", "vol_ratio": None}, False, False
        if sym == "002352.SZ":
            return {"symbol": sym, "price": 37.2, "prev_close": 39.0, "pct": -4.62, "source": "yahoo", "vol_ratio": 2.30}, False, False
        return {"symbol": sym, "price": 1550.0, "prev_close": 1500.0, "pct": 3.33, "source": "yahoo", "vol_ratio": 1.60}, False, False

    def mock_send(config, title, content, dry_run=False, level="regular"):
        pushed_titles.append((title, content))
        return {"channel": "feishu", "dry_run": True, "delivered": False}

    def mock_debate(conn, config, symbol, name, move_text, level, move_value,
                    is_bp=False, now=None, llm_call=None,
                    holding_tag="watch", or_gate_reasons=None, enable_thinking=False,
                    quote=None, benchmark=None):
        assert benchmark and benchmark["name"] == "沪深300"
        if symbol == "002352.SZ":
            raise RuntimeError("模拟首标模型超时")
        return {
            "verdict": debate_mod._validate({
                "core_action": "不动",
                "tactical_action": "持有",
                "dominant_judgment": "茅台逆势走强 3.33%，显著强于沪深300（-0.80%）。",
                "catalyst_tag": "【无消息面】",
                "logic_review": "已核查公告账本无新披露，属资金回流权重白马，核心逻辑未变。",
                "action_boundary": "守住 1520 元则继续持有，跌破 1500 元重估。",
                "exit_ref_price": "1500",
                "uncertain": ["北向资金日内流向"],
            }),
            "cost_rmb": 0.01,
            "blocked": None,
        }

    mon.fetch_symbol = mock_fetch
    mon.push_mod.send_alert = mock_send
    mon.debate_mod.run_debate = mock_debate
    try:
        conn = ledger_mod.init_db(":memory:")
        summary = mon.run_cycle(cfg, conn, ["002352.SZ", "600519.SS"], dry_run=True)
    finally:
        mon.fetch_symbol = orig_fetch
        mon.push_mod.send_alert = orig_send
        mon.debate_mod.run_debate = orig_debate

    assert bench_fetch_count[0] == 1, bench_fetch_count
    assert len(pushed_titles) == 3, pushed_titles
    assert pushed_titles[0][0].startswith("异动提醒：顺丰控股（002352.SZ）紧急下跌")
    assert pushed_titles[1][0].startswith("异动提醒：贵州茅台（600519.SS）常规上涨")
    assert pushed_titles[2][0].startswith("辩论研判：贵州茅台（600519.SS）常规上涨")
    assert "沪深300 -0.80%" in pushed_titles[0][1]
    assert summary["debates_errored"] == 1
    assert summary["debates_run"] == 1


def main():
    test_model_whitelist()
    test_benchmark_and_vol_ratio()
    test_cio_verdict_sanitization()
    sample_card = test_cio_six_line_card()
    test_missing_vol_and_benchmark_honest()
    test_two_stage_non_blocking_with_benchmark()
    print("test_p0_upgrade: all passed")
    print("--- SAMPLE CIO 6-LINE CARD ---")
    print(sample_card)


if __name__ == "__main__":
    main()

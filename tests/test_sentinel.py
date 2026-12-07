"""哨兵抓取合成测试（全部 mock，无网络，直接跑）。

覆盖：fetch_all 合并新闻+公告；非 A/港股返回 not_applicable；
run_sentinel 跳过 not_applicable 标的（不记失败、不告警）。
"""
import os
import sys
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from services import sentinel as sentinel_mod  # noqa: E402
from ledger import ledger as ledger_mod  # noqa: E402

NOW = datetime(2026, 11, 9, 2, 30, tzinfo=ZoneInfo("Asia/Shanghai"))


def _cfg():
    return {
        "thresholds": {"symbols": {
            "300750.SZ": {"name": "宁德时代", "unit": "pct", "regular": 4.72,
                          "emergency": 7.34},
            "AAPL": {"name": "苹果", "unit": "pct", "regular": 3.15,
                     "emergency": 4.92},
        }},
        "sentinel": {
            "industry_keywords": [],
            "grades": {"emergency": ["停牌"], "important": ["回购"],
                       "routine": []},
        },
        "budget": {"dedup_hours": 2},
        "push": {},
    }


def main():
    orig_news = sentinel_mod.fetch_akshare_news
    orig_notices = sentinel_mod.fetch_akshare_notices

    # 1. 非 A/港股 -> not_applicable，不调 AkShare
    items, status = sentinel_mod.fetch_all("AAPL", "20261109")
    assert items == [] and status == "not_applicable", (items, status)
    items, status = sentinel_mod.fetch_all("BTC-USD", "20261109")
    assert status == "not_applicable", status

    # 2. 新闻+公告合并，任一 ok 即 ok
    sentinel_mod.fetch_akshare_news = lambda code: (
        [{"title": "宁德时代 300750 公告：停牌核查", "source": "news",
          "content": "", "url": ""}], "ok")
    sentinel_mod.fetch_akshare_notices = lambda code, date: ([], "boom")
    try:
        items, status = sentinel_mod.fetch_all("300750.SZ", "20261109")
    finally:
        sentinel_mod.fetch_akshare_news = orig_news
        sentinel_mod.fetch_akshare_notices = orig_notices
    assert len(items) == 1 and status == "ok", (items, status)

    # 3. 两源都失败 -> 失败状态，不造假条目
    sentinel_mod.fetch_akshare_news = lambda code: ([], "unavailable: x")
    sentinel_mod.fetch_akshare_notices = lambda code, date: ([], "boom")
    try:
        items, status = sentinel_mod.fetch_all("300750.SZ", "20261109")
    finally:
        sentinel_mod.fetch_akshare_news = orig_news
        sentinel_mod.fetch_akshare_notices = orig_notices
    assert items == [] and "unavailable" in status and "boom" in status, \
        status

    # 4. run_sentinel 跳过 not_applicable：AAPL 不记失败、不告警
    alerts = []

    def recorder(config, title, content, dry_run=False, level="regular"):
        alerts.append(title)
        return {"channel": "test", "dry_run": True}

    def fetch_fn(symbol):
        if symbol == "AAPL":
            return [], "not_applicable"
        return ([{"title": "宁德时代 300750 公告：停牌核查",
                  "source": "test", "content": "", "url": ""}], "ok")

    conn = ledger_mod.init_db(":memory:")
    res = sentinel_mod.run_sentinel(conn, _cfg(), NOW, push_fn=recorder,
                                    fetch_fn=fetch_fn)
    assert res["counts"]["matched"] == 1, res
    assert "AAPL" not in res["sources"], res
    assert res["sources"].get("300750.SZ") == "ok", res
    # 连跑两天：AAPL 始终不触发数据源告警（300750 的紧急推送是预期的，
    # 每次间隔都超过 24 小时去重窗口）
    sentinel_mod.run_sentinel(conn, _cfg(), NOW + timedelta(days=1),
                              push_fn=recorder, fetch_fn=fetch_fn)
    sentinel_mod.run_sentinel(conn, _cfg(), NOW + timedelta(days=2),
                              push_fn=recorder, fetch_fn=fetch_fn)
    assert not any("数据源告警" in t for t in alerts), alerts
    assert all(t.startswith("哨兵紧急") for t in alerts), alerts

    # 5. 同事件不同标题去重（2026-11-21 中际旭创回购）：两篇东财新闻
    # 标题相似度 0.833，阈值 0.85 时漏网、0.80 时合并。
    conn2 = ledger_mod.init_db(":memory:")
    ledger_mod.record_sentinel(
        conn2, NOW.isoformat(), "300308.SZ", "akshare",
        "中际旭创：董事长提议以20亿元—40亿元回购股份", "important", "")
    assert sentinel_mod.is_dup(
        conn2, "300308.SZ",
        "中际旭创获董事长提议 拟斥资20亿至40亿元回购股份", NOW), \
        "同事件不同标题应判重复"

    # 6. 事件解析（2026-12-03 截图实案）：金额、股数、占比、计划/进度、日期
    ev = sentinel_mod.parse_event(
        "中际旭创：首次回购9.92万股，耗资5009.16万元", "", NOW)
    assert abs(ev["amounts_yuan"][0] - 50091600.0) < 1, ev
    assert abs(ev["shares"][0] - 99200.0) < 1, ev
    assert ev["kind"] == "progress", ev
    ev = sentinel_mod.parse_event(
        "中际旭创：11月30日首次回购99162股，耗资5009.16万元", "", NOW)
    assert abs(ev["amounts_yuan"][0] - 50091600.0) < 1, ev
    assert abs(ev["shares"][0] - 99162.0) < 1, ev
    assert str(ev["date"]) == "2026-11-30", ev
    ev = sentinel_mod.parse_event(
        "宁德时代：今日回购329.8万股，耗资约7亿元", "", NOW)
    assert abs(ev["amounts_yuan"][0] - 700000000.0) < 2, ev
    assert str(ev["date"]) == "2026-11-09", ev
    ev = sentinel_mod.parse_event(
        "宁德时代：截至今日已耗资68.11亿元累计回购2615.93万股，"
        "占总股本0.5933%", "", NOW)
    assert abs(ev["amounts_yuan"][0] - 6811000000.0) < 2, ev
    assert abs(ev["pct"] - 0.005933) < 1e-9, ev
    assert ev["kind"] == "progress", ev
    ev = sentinel_mod.parse_event(
        "中际旭创：董事长提议以20亿元—40亿元回购股份", "", NOW)
    assert [abs(a - b) < 2 for a, b in zip(
        ev["amounts_yuan"], [2000000000.0, 4000000000.0])] == [True, True], ev
    assert ev["kind"] == "plan", ev
    ev = sentinel_mod.parse_event(
        "海光信息：拟回购不低于5亿元且不超过8亿元", "", NOW)
    assert [abs(a - b) < 2 for a, b in zip(
        ev["amounts_yuan"], [500000000.0, 800000000.0])] == [True, True], ev
    assert ev["kind"] == "plan", ev

    # 7. 事件级去重（2026-12-03 实案）：金额重合、回购同日、累计 supersede
    def _ev(symbol, keyword, title, content=""):
        e = sentinel_mod.parse_event(title, content, NOW)
        e["symbol"] = symbol
        e["keyword"] = keyword
        if e["date"] is None:
            e["date"] = NOW.date()
        return e

    zj1 = _ev("300308.SZ", "回购",
              "中际旭创：首次回购9.92万股，耗资5009.16万元")
    zj2 = _ev("300308.SZ", "回购",
              "中际旭创：11月30日首次回购99162股，耗资5009.16万元")
    assert sentinel_mod.same_event(zj1, zj2), "同金额应判同一事件"
    nd_day = _ev("300750.SZ", "回购",
                 "宁德时代：今日回购329.8万股，耗资约7亿元")
    nd_tot = _ev("300750.SZ", "回购",
                 "宁德时代：截至今日已耗资68.11亿元累计回购2615.93万股，"
                 "占总股本0.5933%")
    assert sentinel_mod.same_event(nd_day, nd_tot), "回购同日应判同一事件"
    other = _ev("300750.SZ", "回购",
                "宁德时代：11月19日回购85.05万股，耗资约2亿元")
    assert not sentinel_mod.same_event(nd_day, other), \
        "不同日不同金额不是同一事件"
    fin1 = _ev("300750.SZ", "财报", "宁德时代：三季度净利润100亿元")
    fin2 = _ev("300750.SZ", "财报", "宁德时代：三季度营收200亿元")
    assert not sentinel_mod.same_event(fin1, fin2), \
        "财报同日不同金额不是同一事件"
    # 账本已有当日 7 亿：累计 68 亿不算重复（supersede），再来一条 7 亿算重复
    conn3 = ledger_mod.init_db(":memory:")
    ledger_mod.record_sentinel(
        conn3, NOW.isoformat(), "300750.SZ", "akshare",
        "宁德时代：今日回购329.8万股，耗资约7亿元", "important", "")
    assert not sentinel_mod.is_dup(
        conn3, "300750.SZ",
        "宁德时代：截至今日已耗资68.11亿元累计回购2615.93万股，"
        "占总股本0.5933%", NOW, event=nd_tot,
        grades={"emergency": ["停牌"], "important": ["回购"]}), "累计更大应放行"
    assert sentinel_mod.is_dup(
        conn3, "300750.SZ", "宁德时代：今日回购329.8万股，耗资约7亿元",
        NOW, event=nd_day,
        grades={"emergency": ["停牌"], "important": ["回购"]}), "同金额同日应判重复"

    # 8. 回购按市值比例分级（用户 2026-12-04 定：比例 >= 0.2% 或金额 > 5 亿）
    buyback_cfg = {"ratio_threshold": 0.002,
                   "amount_threshold_yuan": 500_000_000}
    caps = {"300308": 5702.61e8, "300750": 9793.57e8, "600309": 2158.77e8,
            "688041": 4724.09e8, "603288": 2057.08e8, "688012": 2643.74e8,
            "600305": 73.46e8, "300628": 535.40e8}

    def _grade(title, content, code):
        e = sentinel_mod.parse_event(title, content, NOW)
        return sentinel_mod.grade_buyback(e, caps.get(code), buyback_cfg)

    assert _grade("中际旭创：董事长提议以20亿元—40亿元回购股份", "",
                  "300308") == "important"  # 上限 40 亿 / 5702 亿 = 0.70%
    assert _grade("万华化学：董事长提议回购3亿元—5亿元", "",
                  "600309") == "important"  # 上限 5 亿 / 2158 亿 = 0.23%
    assert _grade("海光信息：拟回购不低于5亿元且不超过8亿元", "",
                  "688041") == "important"  # 0.17% 但 8 亿 > 5 亿
    assert _grade("中际旭创：11月30日首次回购99162股，耗资5009.16万元",
                  "占总股本0.0084%", "300308") == "routine"
    assert _grade("宁德时代：截至今日已耗资68.11亿元累计回购2615.93万股",
                  "占总股本0.5933%", "300750") == "important"
    assert _grade("恒顺醋业：已回购239.46万股，支付总金额1.09亿元",
                  "占总股本0.036%", "600305") == "routine"  # 自带占比优先
    assert _grade("海天味业：累计回购9.81亿元", "占总股本0.4872%",
                  "603288") == "important"
    assert _grade("中微公司：累计回购3.09亿元", "占总股本0.1318%",
                  "688012") == "routine"
    assert _grade("中微公司：累计回购3.09亿元", "",
                  "688012") == "routine"  # 无占比时金额/市值算
    assert _grade("绿联科技：首次回购499.44万元", "占总股本0.0189%",
                  "300628") == "routine"
    assert _grade("某公司：拟回购股份", "", "300308") == "routine"  # 无金额无占比不推
    assert _grade("某公司：拟回购40亿元", "", "999999") == "important"  # 无市值时金额规则兜底
    assert _grade("某公司：拟回购3亿元", "", "999999") == "routine"

    # 9. 每轮摘要合并（用户 2026-12-04 定）：重要项一轮一条，摘要给前五条；
    # 紧急仍立即单推；LLM 返回的 {"summary": ...} 要解析，不推花括号。
    def _cfg_buyback():
        cfg = _cfg()
        cfg["thresholds"]["symbols"]["300308.SZ"] = {
            "name": "中际旭创", "unit": "pct", "regular": 5.0,
            "emergency": 8.0}
        cfg["sentinel"]["buyback"] = {
            "ratio_threshold": 0.002, "amount_threshold_yuan": 500_000_000}
        return cfg

    digest_pushes = []

    def digest_recorder(config, title, content, dry_run=False,
                        level="regular"):
        digest_pushes.append((title, content, level))
        return {"channel": "test", "dry_run": True}

    def digest_fetch(symbol):
        if symbol == "AAPL":
            return [], "not_applicable"
        if symbol == "300750.SZ":
            return ([{"title": "宁德时代 300750 公告：停牌核查",
                      "source": "test", "content": "", "url": ""},
                     {"title": "宁德时代：今日回购329.8万股，耗资约7亿元",
                      "source": "test", "content": "", "url": ""},
                     {"title": "宁德时代：截至今日已耗资68.11亿元累计回购"
                               "2615.93万股，占总股本0.5933%",
                      "source": "test", "content": "", "url": ""}], "ok")
        return ([{"title": "中际旭创：董事长提议以20亿元—40亿元回购股份",
                  "source": "test", "content": "", "url": ""},
                 {"title": "中际旭创：11月30日首次回购99162股，"
                           "耗资5009.16万元",
                  "source": "test", "content": "占总股本0.0084%",
                  "url": ""}], "ok")

    def json_summary_mock(system, user, max_tokens):
        return '{"summary": "摘要文本"}', {}, 0.001

    conn4 = ledger_mod.init_db(":memory:")
    res = sentinel_mod.run_sentinel(
        conn4, _cfg_buyback(), NOW, push_fn=digest_recorder,
        llm_call=json_summary_mock, fetch_fn=digest_fetch,
        market_caps={"300308": 5702.61e8, "300750": 9793.57e8})
    assert res["counts"]["matched"] == 4, res
    assert res["counts"]["pushed_emergency"] == 1, res
    assert res["counts"]["pushed_important"] == 2, res
    assert res["counts"]["ledger_only"] == 1, res
    assert res["counts"]["skipped_dup"] == 1, res
    assert res["counts"]["pushed_digest"] == 1, res
    assert len(digest_pushes) == 2, digest_pushes
    assert digest_pushes[0][0].startswith("哨兵紧急"), digest_pushes
    digest_title, digest_body, digest_level = digest_pushes[1]
    assert digest_title.startswith("哨兵重要摘要"), digest_title
    assert digest_level == "regular", digest_pushes
    assert "68.11亿元累计回购" in digest_body, digest_body
    assert "20亿元—40亿元回购" in digest_body, digest_body
    assert "今日回购329.8万股" not in digest_body, digest_body  # 同事件已去重
    assert "首次回购99162股" not in digest_body, digest_body  # 小额只记账
    assert "摘要文本" in digest_body, digest_body
    assert '{"summary"' not in digest_body, digest_body

    print("test_sentinel: all passed")


if __name__ == "__main__":
    main()

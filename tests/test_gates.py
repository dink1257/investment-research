"""门控链单元测试（无网络、无第三方依赖，直接跑）。"""
import os
import sys
from datetime import datetime, timedelta

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core import gates  # noqa: E402
from ledger import ledger as ledger_mod  # noqa: E402

BJ = gates.BEIJING


def dt(y, m, d, hh, mm=0):
    return datetime(y, m, d, hh, mm, tzinfo=BJ)


def main():
    # ---- 交易时段 ----
    assert gates.in_trading_session("600519.SS", dt(2026, 10, 27, 10, 0))
    assert not gates.in_trading_session("600519.SS", dt(2026, 10, 27, 12, 0))
    assert not gates.in_trading_session("600519.SS", dt(2026, 11, 1, 10, 0))
    assert gates.in_trading_session("0700.HK", dt(2026, 10, 27, 10, 0))
    assert not gates.in_trading_session("0700.HK", dt(2026, 10, 27, 12, 30))
    # 美股：10-27 夏令时，北京时间 22:00 在盘中、10:00 不在
    assert gates.in_trading_session("META", dt(2026, 10, 27, 22, 0))
    assert not gates.in_trading_session("META", dt(2026, 10, 27, 10, 0))
    # 美股：11-03 冬令时，23:00 在盘中、22:00 未开盘
    assert gates.in_trading_session("META", dt(2026, 11, 3, 23, 0))
    assert not gates.in_trading_session("META", dt(2026, 11, 3, 22, 0))
    assert gates.in_trading_session("BTC-USD", dt(2026, 11, 1, 10, 0))
    assert gates.in_trading_session("BZ=F", dt(2026, 10, 27, 10, 0))
    assert not gates.in_trading_session("BZ=F", dt(2026, 11, 1, 10, 0))

    cfg = {"budget": {"dedup_hours": 2}, "gate_chain": {}}

    def fresh():
        return ledger_mod.init_db(":memory:")

    now = datetime.now(BJ)
    # ---- 全过（加密货币，无时段限制）----
    assert gates.evaluate(cfg, fresh(), "BTC-USD", "regular", {}, now) \
        == (True, None)
    # ---- enabled / not_expired ----
    assert gates.evaluate(cfg, fresh(), "BTC-USD", "regular",
                          {"enabled": False}, now) == (False, "enabled")
    assert gates.evaluate(cfg, fresh(), "BTC-USD", "regular",
                          {"expires_at": "2020-01-01T00:00:00+08:00"},
                          now) == (False, "not_expired")
    assert gates.evaluate(cfg, fresh(), "BTC-USD", "regular",
                          {"expires_at": "2999-01-01T00:00:00+08:00"},
                          now) == (True, None)
    # ---- 每日上限（缺省 2 次触发，只数“异动提醒”行）----
    # （2026-11-13 改：按触发次数算，一次触发写两行，故只数提醒行。）
    conn = fresh()
    for _ in range(2):
        ledger_mod.record_alert(conn, now.isoformat(), "BTC-USD", "regular",
                                5.0, "异动提醒：比特币", pushed=1)
    assert gates.evaluate(cfg, conn, "BTC-USD", "regular", {}, now) \
        == (False, "daily_limit")
    # ---- 两档提醒（2026-11-13 用户定）：第 2 次须 ≥2 倍阈值且升档 ----
    # BTC-USD 常规阈值 4.5%，2 倍为 9%。上次触发 5.0%（1 档）。
    # 常规阈值由 symbol_cfg（第 5 个参数）传入。
    cfg2 = {"budget": {"dedup_hours": 2}, "gate_chain": {}}
    conn = fresh()
    ledger_mod.record_alert(conn, now.isoformat(), "BTC-USD", "regular",
                            5.0, "异动提醒：比特币", pushed=1)
    # 同档（6.0% 仍在 1 档）-> escalation 拦
    assert gates.evaluate(cfg2, conn, "BTC-USD", "regular",
                          {"regular": 4.5}, now, move=6.0) \
        == (False, "escalation")
    # 升档（10.0% ≥ 9%，2 档）-> 放行（冷却/去重用另一 conn 测，此处
    # 只验证 escalation 本身；为避开冷却，用一个全新 conn 只放一条
    # 3 小时前的提醒，使冷却与去重都过期）
    conn3 = fresh()
    ledger_mod.record_alert(
        conn3, (now - timedelta(hours=3)).isoformat(), "BTC-USD", "regular",
        5.0, "异动提醒：比特币", pushed=1)
    assert gates.evaluate(cfg2, conn3, "BTC-USD", "regular",
                          {"regular": 4.5}, now, move=10.0) \
        == (True, None)
    # ---- 冷却（缺省 30 分钟）----
    conn = fresh()
    ledger_mod.record_alert(conn, (now - timedelta(minutes=10)).isoformat(),
                            "BTC-USD", "regular", 5.0, "t", pushed=1)
    assert gates.evaluate(cfg, conn, "BTC-USD", "regular", {}, now) \
        == (False, "cooldown")
    # ---- 去重（同级别 2 小时内）----
    conn = fresh()
    ledger_mod.record_alert(conn, (now - timedelta(hours=1)).isoformat(),
                            "BTC-USD", "regular", 5.0, "t", pushed=1)
    assert gates.evaluate(cfg, conn, "BTC-USD", "regular", {}, now) \
        == (False, "dedup")
    assert gates.evaluate(cfg, conn, "BTC-USD", "emergency", {}, now) \
        == (True, None)
    # ---- 期货单独规则（2026-11-27 用户定）：第 2 次只认升级 ----
    # NQ=F 常规阈值 2.37%，2 倍为 4.74%。上次触发 3.0%（1 档）。
    fri = dt(2026, 11, 27, 10, 0)  # 周五，期货交易时段内
    cfg_f = {"budget": {"dedup_hours": 2}, "gate_chain": {}}
    conn = fresh()
    ledger_mod.record_alert(conn, fri.isoformat(), "NQ=F", "regular",
                            3.0, "异动提醒：纳指期货", pushed=1)
    # 同档（3.5% 仍在 1 档）-> futures_escalation 拦
    assert gates.evaluate(cfg_f, conn, "NQ=F", "regular",
                          {"regular": 2.37}, fri, move=3.5) \
        == (False, "futures_escalation")
    # 升档（5.0% ≥ 4.74%，2 档）-> 放行（冷却/去重须过期：上次提醒
    # 须在 30 分钟/2 小时前；用一个全新 conn 只放一条 3 小时前的提醒）
    conn3 = fresh()
    ledger_mod.record_alert(
        conn3, (fri - timedelta(hours=3)).isoformat(), "NQ=F", "regular",
        3.0, "异动提醒：纳指期货", pushed=1)
    assert gates.evaluate(cfg_f, conn3, "NQ=F", "regular",
                          {"regular": 2.37}, fri, move=5.0) \
        == (True, None)
    # 首次触发已是 2 档（5.0%）-> 第 2 次再怎么升档也升不上去，拦
    conn4 = fresh()
    ledger_mod.record_alert(conn4, fri.isoformat(), "NQ=F", "emergency",
                            5.0, "异动提醒：纳指期货", pushed=1)
    assert gates.evaluate(cfg_f, conn4, "NQ=F", "emergency",
                          {"regular": 2.37}, fri, move=6.0) \
        == (False, "futures_escalation")
    # move 缺失 -> 直接拦（fail-closed），不让时间到了单独放行
    # （冷却/去重过期后同档位重新越阈值，也不能靠时间推第二次）
    assert gates.evaluate(cfg_f, conn, "NQ=F", "regular",
                          {"regular": 2.37}, fri) \
        == (False, "futures_escalation")
    # 期货首次触发正常放行；非期货不受影响（同档第 2 次仍走通用
    # escalation，BTC-USD 已在上面测过）
    assert gates.evaluate(cfg_f, fresh(), "NQ=F", "regular",
                          {"regular": 2.37}, fri, move=3.0) \
        == (True, None)

    # ---- 辩论结论收紧（2026-11-27 用户定）：首次或合规升级才推 ----
    conn = fresh()
    assert gates.is_first_or_upgrade(conn, "BTC-USD", 5.0, False,
                                     {"regular": 4.5}, 0) is True
    ledger_mod.record_alert(conn, now.isoformat(), "BTC-USD", "regular",
                            5.0, "异动提醒：比特币", pushed=1)
    assert gates.is_first_or_upgrade(conn, "BTC-USD", 6.0, False,
                                     {"regular": 4.5}, 1) is False
    assert gates.is_first_or_upgrade(conn, "BTC-USD", 10.0, False,
                                     {"regular": 4.5}, 1) is True
    assert gates.is_first_or_upgrade(conn, "BTC-USD", None, False,
                                     {"regular": 4.5}, 1) is False
    assert gates.is_first_or_upgrade(conn, "BTC-USD", 10.0, False,
                                     {"regular": 4.5}, 2) is False
    # ---- 安静时段（未配置恒过；配置后常规档拦、紧急档过）----
    assert gates.evaluate(cfg, fresh(), "BTC-USD", "regular", {},
                          dt(2026, 10, 27, 3, 0)) == (True, None)
    cfg_q = {"budget": {"dedup_hours": 2},
             "gate_chain": {"quiet_hours": [0, 7]}}
    assert gates.evaluate(cfg_q, fresh(), "BTC-USD", "regular", {},
                          dt(2026, 10, 27, 3, 0)) == (False, "quiet_hours")
    assert gates.evaluate(cfg_q, fresh(), "BTC-USD", "emergency", {},
                          dt(2026, 10, 27, 3, 0)) == (True, None)
    print("test_gates: all passed")


if __name__ == "__main__":
    main()

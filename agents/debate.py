"""辩论（P0 选项 B：买方 CIO 模板 + 大盘相对强弱/量比事实注入 + 强校验）。

- 兼容三代 Schema 校验：CioVerdictV2（买方 CIO 主线）、V1_REQUIRED、LEGACY_REQUIRED。
- 废除 CioVerdictV2 下的“信心≤2 机械降级为观望”，让归因状态与风控动作解耦。
- 禁止输出“近 7 天无重大诱因”，并把真实行情、量比、大盘相对强弱注入简报。
"""
import inspect
import json
import os
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from agents import llm as llm_mod
from core import budget as budget_mod
from ledger import ledger as ledger_mod

BEIJING = ZoneInfo("Asia/Shanghai")
PROMPT_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                          "prompts")
LEGACY_REQUIRED = [
    "bull", "bear", "bull_rebuttal", "bear_rebuttal", "verdict",
    "target_range", "position", "stop_loss", "confidence", "uncertain",
]
V1_REQUIRED = [
    "direction", "summary", "attribution_status", "attribution_summary",
    "bull_core", "bear_core", "watch_trigger", "invalidation_condition",
    "confidence", "uncertain",
]
CIO_REQUIRED = [
    "core_action", "tactical_action", "dominant_judgment",
    "catalyst_tag", "logic_review", "action_boundary", "uncertain",
]
VALID_CATALYST_TAGS = {"【公告】", "【新闻】", "【无消息面】"}
_LEVEL_CN = {"regular": "常规异动", "emergency": "重大异动"}
_HOLDING_CN = {"core": "核心底仓", "tactical": "机动持仓", "watch": "空仓观察"}


def load_prompt(name):
    """加载提示词模板。"""
    with open(os.path.join(PROMPT_DIR, name), encoding="utf-8") as f:
        return f.read()


def get_cause_brief(conn, symbol, now):
    """哨兵账本近 7 天该标的的紧急/重要项。"""
    since = (now - timedelta(days=7)).isoformat()
    rows = ledger_mod.recent_sentinel(conn, symbol, since, limit=10)
    lines = [f"【{grade}】{title}（{ts[:10]}）"
             for ts, title, grade in rows if grade in ("emergency",
                                                       "important")]
    industry = ledger_mod.recent_sentinel(conn, "", since, limit=3)
    for ts, title, grade in industry:
        if grade in ("emergency", "important"):
            lines.append(f"【行业-{grade}】{title}（{ts[:10]}）")
    return "\n".join(lines)


def _clean_nullable_str(val):
    """清洗模型输出的空值/伪空字符串，绝不保留 'None' 或 'null'。"""
    if val is None:
        return None
    s = str(val).strip()
    if not s or s.lower() in ("none", "null", "n/a", "无", "暂无"):
        return None
    return s


def _sanitize_exit_ref(val, boundary):
    """隔离退出参考位与长文本条件：防止作废长文本污染退出参考位。"""
    cleaned = _clean_nullable_str(val)
    if cleaned is None:
        return None, boundary
    bad_markers = ("作废", "如果", "若出现", "任一情况", "跌破何价", "公告")
    if len(cleaned) > 24 or any(m in cleaned for m in bad_markers):
        if not boundary:
            boundary = cleaned
        return None, boundary
    return cleaned, boundary


def _sanitize_forbidden_phrase(text):
    """禁止输出“近 7 天无重大诱因”等负面断言。"""
    s = (text or "").strip()
    if "无重大诱因" in s or "无明显诱因" in s:
        return s.replace("无重大诱因", "未见新公告或催化披露").replace(
            "无明显诱因", "未见新公告或催化披露"
        )
    return s


def _validate(verdict):
    """校验 CioVerdictV2（兼容 V1 与 Legacy），并做空值与风控字段清洗。"""
    if not isinstance(verdict, dict):
        raise ValueError("结论不是 JSON 对象")
    is_cio = all(k in verdict for k in CIO_REQUIRED)
    is_v1 = (not is_cio) and all(k in verdict for k in V1_REQUIRED)
    is_legacy = (not is_cio and not is_v1) and all(
        k in verdict for k in LEGACY_REQUIRED
    )
    if not is_cio and not is_v1 and not is_legacy:
        missing = [k for k in CIO_REQUIRED if k not in verdict]
        raise ValueError(f"结论缺字段：{missing}")

    if is_cio:
        tag = str(verdict.get("catalyst_tag", "")).strip()
        if tag not in VALID_CATALYST_TAGS:
            verdict["catalyst_tag"] = "【无消息面】"
        verdict["dominant_judgment"] = _sanitize_forbidden_phrase(
            verdict.get("dominant_judgment", "")
        )
        verdict["logic_review"] = _sanitize_forbidden_phrase(
            verdict.get("logic_review", "")
        )
        boundary = _clean_nullable_str(verdict.get("action_boundary"))
        exit_ref, boundary = _sanitize_exit_ref(
            verdict.get("exit_ref_price"), boundary
        )
        verdict["exit_ref_price"] = exit_ref
        verdict["action_boundary"] = boundary or "待确认企稳或公告后再调整仓位"
        # 兼容账本与旧消费端字段
        verdict.setdefault(
            "verdict",
            f"核心：{verdict['core_action']}｜机动：{verdict['tactical_action']}",
        )
        verdict.setdefault("target_range", None)
        verdict.setdefault("stop_loss", verdict["action_boundary"])
        verdict.setdefault("confidence", 3)
        return verdict

    try:
        conf = int(verdict["confidence"])
    except Exception as e:  # noqa: BLE001
        raise ValueError(f"confidence 非整数：{verdict['confidence']}") from e
    verdict["confidence"] = max(1, min(5, conf))

    if is_v1:
        verdict["attribution_summary"] = _sanitize_forbidden_phrase(
            verdict.get("attribution_summary", "")
        )
        inv = _clean_nullable_str(verdict.get("invalidation_condition"))
        exit_ref, inv = _sanitize_exit_ref(verdict.get("exit_ref_price"), inv)
        inv = inv or "暂无额外证伪条件"
        verdict["exit_ref_price"] = exit_ref
        verdict["invalidation_condition"] = inv
        verdict["watch_trigger"] = (
            _clean_nullable_str(verdict.get("watch_trigger"))
            or "等待放量或板块同步信号后复评"
        )
        verdict.setdefault("verdict", f"{verdict['direction']}：{verdict['summary']}")
        verdict.setdefault("target_range", None)
        verdict.setdefault("stop_loss", inv)
    else:
        verdict["target_range"] = _clean_nullable_str(verdict.get("target_range"))
        verdict["stop_loss"] = (
            _clean_nullable_str(verdict.get("stop_loss")) or "暂无明确风控位"
        )
    return verdict


def _invoke_llm(call, system_prompt, prompt, max_tokens, enable_thinking):
    """兼容旧版 MockLLM（仅 3 参数）与新版 call_qwen（含 enable_thinking）。"""
    try:
        sig = inspect.signature(call)
        if "enable_thinking" in sig.parameters:
            return call(system_prompt, prompt, max_tokens,
                        enable_thinking=enable_thinking)
    except (TypeError, ValueError):
        pass
    return call(system_prompt, prompt, max_tokens)


def _call_and_record(conn, prompt, symbol, title, now, llm_call,
                     enable_thinking=False):
    """调一次 LLM（解析失败重试一次）-> 写账本 + 成本。"""
    call = llm_call or llm_mod.call_qwen
    total_cost = 0.0
    verdict = None
    last_error = ""
    for _ in range(2):
        try:
            text, _usage, cost = _invoke_llm(
                call, llm_mod.SYSTEM_PROMPT, prompt, 6000, enable_thinking
            )
            total_cost += cost
            verdict = _validate(llm_mod.parse_json(text))
            break
        except ValueError as e:  # noqa: BLE001
            last_error = str(e)
    budget_mod.record_llm_cost(conn, now, llm_mod.MODEL, total_cost)
    if verdict is None:
        err = {"error": "parse_failed", "detail": last_error}
        ledger_mod.record_judgment(conn, now.isoformat(), "debate", symbol,
                                   title,
                                   json.dumps(err, ensure_ascii=False),
                                   total_cost)
        return {"error": "parse_failed", "detail": last_error,
                "cost_rmb": total_cost}
    # 仅旧版 Schema 保留机械降级；CioVerdictV2 由买方规则直接给明确动作
    if "core_action" not in verdict and verdict.get("confidence", 3) <= 2:
        verdict["downgraded"] = True
        verdict["effective_stance"] = "观望"
    ledger_mod.record_judgment(conn, now.isoformat(), "debate", symbol,
                               title,
                               json.dumps(verdict, ensure_ascii=False),
                               total_cost)
    return {"verdict": verdict, "cost_rmb": total_cost, "blocked": None}


def run_debate(conn, config, symbol, name, move_text, level, move_value,
               is_bp=False, now=None, llm_call=None,
               holding_tag="watch", or_gate_reasons=None,
               enable_thinking=False, quote=None, benchmark=None):
    """开一场阶段 B 买方 CIO 研判。"""
    now = now or datetime.now(BEIJING)
    allowed, reason = budget_mod.check_debate(conn, config, symbol, level,
                                              move_value, is_bp, now)
    if not allowed:
        return {"blocked": reason}
    cause_raw = get_cause_brief(conn, symbol, now)
    or_reasons = list(or_gate_reasons or [])
    if level == "emergency" and "emergency" not in or_reasons:
        or_reasons.append("emergency")
    if holding_tag in ("core", "tactical") and "holding_hit" not in or_reasons:
        or_reasons.append("holding_hit")
    if cause_raw and "new_evidence" not in or_reasons:
        or_reasons.append("new_evidence")

    if not or_reasons:
        sym_cfg = config.get("thresholds", {}).get("symbols", {}).get(
            symbol, {})
        regular = sym_cfg.get("regular_bp") if is_bp else sym_cfg.get("regular")
        if not regular or abs(move_value or 0) < 1.5 * regular:
            return {"blocked": "no_cause_marginal"}

    cause = cause_raw or "未见公司新公告或催化（已核查本地哨兵近 7 天公告与新闻账本）"
    level_cn = _LEVEL_CN.get(level, str(level))
    holding_cn = _HOLDING_CN.get(holding_tag, "空仓观察")

    vol_txt = "量比暂缺"
    price_txt = "现价暂缺"
    if quote:
        price_txt = f"现价 {quote.get('price')}（前收 {quote.get('prev_close')}）"
        if quote.get("vol_ratio") is not None:
            vol_txt = f"量比 {quote['vol_ratio']:.2f}×"

    bench_txt = "大盘对照暂缺"
    if benchmark and benchmark.get("pct") is not None:
        bench_txt = (
            f"{benchmark['name']} {benchmark['pct']:+.2f}%，"
            f"相对强弱 {benchmark['rel_pp']:+.2f} 个百分点"
        )

    brief = (
        f"标的：{name}（{symbol}）；持仓状态：{holding_tag}（{holding_cn}）；"
        f"异动：{move_text}；级别：{level_cn}；触发原因：{', '.join(or_reasons) or '幅度显著'}；\n"
        f"盘面事实：{price_txt}；{vol_txt}；{bench_txt}；\n"
        f"已核查公告与新闻：\n{cause}"
    )
    prompt = load_prompt("debate.md").replace("{brief}", brief)
    return _call_and_record(conn, prompt, symbol,
                            f"辩论研判：{name}（{symbol}）", now, llm_call,
                            enable_thinking=enable_thinking)


def get_industry_brief(conn, now):
    """哨兵账本近 7 天的行业项（主题辩论的诱因；个股项不混入）。"""
    since = (now - timedelta(days=7)).isoformat()
    rows = ledger_mod.recent_sentinel(conn, "", since, limit=5)
    lines = [f"【行业-{grade}】{title}（{ts[:10]}）"
             for ts, title, grade in rows if grade in ("emergency",
                                                       "important")]
    return "\n".join(lines)


def run_topic_debate(conn, config, topic, now=None, llm_call=None):
    """就一个行业/政策主题开一场辩论。"""
    now = now or datetime.now(BEIJING)
    symbol = "topic:" + topic[:60]
    allowed, reason = budget_mod.check_debate(conn, config, symbol,
                                              "regular", 0, False, now)
    if not allowed:
        return {"blocked": reason}
    cause = get_industry_brief(conn, now) or \
        "暂无行业新催化（已核查本地哨兵近 7 天行业动态账本）"
    brief = (f"主题：{topic}（行业/政策问题，非单个标的异动）\n"
             f"相关动态：\n{cause}")
    prompt = load_prompt("debate.md").replace("{brief}", brief)
    res = _call_and_record(conn, prompt, symbol,
                           f"辩论研判（主题）：{topic}", now, llm_call,
                           enable_thinking=False)
    if res.get("verdict") is not None:
        res["topic"] = topic
    return res

"""Phase 9 规则预分类单测：确定性兜底不会被 LLM 推翻/误带。"""
from analyzer.classify import HIGH_CONFIDENCE, rule_hint


def _r(status, category="positive", error=None):
    return {"status": status, "category": category, "error": error}


def test_gateway_errors_are_environment_not_real_defects():
    """实弹复盘：inventory/recommendation 未暴露端口 -> 63 条 502 曾被误标
    REAL_DEFECT(0.8) 当 hint 喂给 LLM，诱导判成真缺陷。502/503/504 同属
    网关层上游不可用，必须高置信直接定类 ENVIRONMENT（零 token、零误导）。"""
    for status in (502, 503, 504):
        cls, conf, why = rule_hint(_r(status))
        assert (cls, conf) == ("ENVIRONMENT", HIGH_CONFIDENCE), (status, cls, conf)
        assert "网关" in why or "熔断" in why


def test_real_5xx_still_defect_candidate():
    """真实 500/501 仍走 REAL_DEFECT 候选（低置信进 LLM 语义确认，不冤枉）。"""
    for status in (500, 501, 505):
        cls, conf, _ = rule_hint(_r(status))
        assert cls == "REAL_DEFECT" and conf < HIGH_CONFIDENCE


def test_connection_failures_are_environment():
    cls, conf, _ = rule_hint(_r(0, error="HTTP error: ConnectError"))
    assert (cls, conf) == ("ENVIRONMENT", HIGH_CONFIDENCE)


def test_not_found_wrapped_by_200_is_expectation_issue():
    cls, conf, _ = rule_hint(_r(200, category="not_found"))
    assert cls == "EXPECTATION_ISSUE" and conf < HIGH_CONFIDENCE


def test_409_is_data_state():
    cls, conf, _ = rule_hint(_r(409))
    assert cls == "DATA_STATE" and conf < HIGH_CONFIDENCE


def test_unknown_status_defers_to_llm():
    assert rule_hint(_r(401, category="positive"))[0] is None

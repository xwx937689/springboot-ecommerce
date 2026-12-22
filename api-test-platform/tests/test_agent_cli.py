"""cli 域路由过滤的纯函数测试（cli.main 接线仍以冒烟验证）。"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agent.cli import filter_api_queue, resolve_domain

_TP = {"id": "TP-001", "title": "异常：重复提交订单应只生成一笔"}
_TP_DOC = {"id": "TP-002", "title": "正向：章节中包含对需求提出背景的描述内容"}
_TP_DATA = {"id": "TP-003", "title": "让利金额写入支付行商品行时落库一致"}
_TPS = {t["id"]: t for t in (_TP, _TP_DOC, _TP_DATA)}


def _queue(*tp_ids):
    return [{"case_id": f"TC-{i}", "tp_id": tp_id} for i, tp_id in enumerate(tp_ids, 1)]


def test_api_domain_kept():
    kept, skipped = filter_api_queue(_queue("TP-001"), _TPS)
    assert len(kept) == 1 and kept[0]["tp_id"] == "TP-001"
    assert sum(skipped.values()) == 0


def test_doc_spec_filtered():
    kept, skipped = filter_api_queue(_queue("TP-002"), _TPS)
    assert kept == [] and skipped["doc_spec"] == 1


def test_mixed_queue_filtered_with_breakdown():
    kept, skipped = filter_api_queue(_queue("TP-001", "TP-002", "TP-003"), _TPS)
    assert [c["tp_id"] for c in kept] == ["TP-001"]
    assert skipped == {"doc_spec": 1, "data_layer": 1, "ui": 0}


def test_pre_tagged_domain_respected():
    # 产物已打标时优先用产物字段，不重复现判
    tps = {"TP-X": {"id": "TP-X", "title": "章节应包含XX", "domain": "api"}}
    kept, skipped = filter_api_queue(_queue("TP-X"), tps)
    assert len(kept) == 1 and sum(skipped.values()) == 0


def test_wordlist_overrides_preflight_api_miss():
    # Phase 20：TP-058 类「B2B 让利金额读取」preflight 误判 api，词表强信号保守纠偏
    tp = {"id": "TP-058", "title": "售后订单部分退款状态下 B2B 让利金额读取"}
    assert resolve_domain(tp, {"domain": "api"}) == ("data_layer", "wordlist_override")
    verdicts = {"TP-058": {"domain": "api", "reason": "误判"}}
    kept, skipped = filter_api_queue(_queue("TP-058"), {"TP-058": tp}, verdicts)
    assert kept == [] and skipped["data_layer"] == 1


def test_resolve_domain_source_priority():
    tp = {"id": "TP-1", "title": "章节应包含XX"}
    assert resolve_domain(tp, {"domain": "doc_spec"}) == ("doc_spec", "preflight")
    assert resolve_domain(tp, {"domain": "ui"}) == ("ui", "preflight")
    assert resolve_domain(dict(tp, domain="api"), {"domain": "doc_spec"}) == ("api", "product")
    assert resolve_domain({"id": "TP-2", "title": "重复提交订单"}) == ("api", "wordlist")

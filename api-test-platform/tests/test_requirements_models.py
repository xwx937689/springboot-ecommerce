"""Phase 23 - 大文档 ID 校验：>999 条时允许 4 位及以上（原 ^TP-\\d{3}$ 崩溃）。"""
import pytest
from pydantic import ValidationError

from requirements.models import (
    RequirementAnalysis,
    ReqModule,
    TestPoint as TP,
)


def _minimal_analysis(tp_id: str) -> dict:
    return dict(
        schema_version="1.1",
        source_file="big.docx", source_name="big.docx", source_path="big.docx",
        source_sha256="0" * 64, analyzed_at="2026-12-31T00:00:00+00:00",
        modules=[ReqModule(id="M001", title="章节", level=1)],
        rules=[], criteria=[], findings=[],
        test_points=[TP(id=tp_id, title="大文档测试点", ac_id="",
                        expected_results="通过", module_id="M001")],
    )


def test_tp_id_over_999_allowed():
    # 回归：17.8k 字符 docx 生成 TP-1000 时曾因 ^TP-\d{3}$ 崩溃导致整条流水线失败
    a = RequirementAnalysis(**_minimal_analysis("TP-1000"))
    assert a.test_points[0].id == "TP-1000"


def test_tp_id_too_short_still_rejected():
    with pytest.raises(ValidationError):
        RequirementAnalysis(**_minimal_analysis("TP-12"))

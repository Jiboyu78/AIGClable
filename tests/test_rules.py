"""规则引擎测试：判定准确率是项目的核心指标（方案 §1.4 / §8.1 A3）。"""

from __future__ import annotations

import pytest

from aigclabel.models import ExplicitMark, MediaKind, Severity
from aigclabel.rules import engine
from aigclabel.rules.pack import RulePackError, load_pack, merge_platform, parse_pack


@pytest.fixture(scope="module")
def gb():
    return load_pack("gb45438-2025")


@pytest.fixture()
def good_fields() -> dict[str, str]:
    return {
        "Label": "1",
        "ContentProducer": "NeomaStudio",
        "ProduceID": "V6AQGK9WTZJ4EX4RRAM7MAV4HH",
        "ReservedCode1": "a" * 64,
        "ContentPropagator": "NeomaStudio",
        "PropagateID": "V6AQGK9WTZJ4EX4RRAM7MAV4HH",
        "ReservedCode2": "",
    }


class TestPackLoading:
    def test_builtin_pack_loads(self, gb) -> None:
        assert gb.id == "gb45438-2025"
        assert gb.effective_date == "2025-09-01"
        assert len(gb.fields) >= 7

    def test_appendix_e_fields_present(self, gb) -> None:
        keys = {f.key for f in gb.fields}
        for key in (
            "Label",
            "ContentProducer",
            "ProduceID",
            "ReservedCode1",
            "ContentPropagator",
            "PropagateID",
            "ReservedCode2",
        ):
            assert key in keys, f"附录 E 字段缺失：{key}"

    def test_platforms_attached(self, gb) -> None:
        assert "xiaohongshu" in gb.platforms
        assert "wechat" in gb.platforms

    def test_wechat_declaration_is_blocker(self, gb) -> None:
        """微信公告用「需主动进行声明」表述，属义务条款，因此判 blocker。"""
        wx = merge_platform(gb, "wechat")
        decl = [f for f in wx.fields if f.key == "PlatformDeclaration"]
        assert decl and decl[0].severity is Severity.BLOCKER

    def test_xiaohongshu_declaration_is_warn(self, gb) -> None:
        xhs = merge_platform(gb, "xiaohongshu")
        decl = [f for f in xhs.fields if f.key == "PlatformDeclaration"]
        assert decl and decl[0].severity is Severity.WARN

    def test_unknown_pack_raises(self) -> None:
        with pytest.raises(RulePackError):
            load_pack("no-such-pack")

    def test_bad_severity_rejected(self) -> None:
        with pytest.raises(RulePackError):
            parse_pack(
                {
                    "standard": "x",
                    "fields": [{"key": "K", "severity": "fatal", "clause": "1"}],
                }
            )

    def test_bad_regex_rejected(self) -> None:
        with pytest.raises(RulePackError):
            parse_pack(
                {
                    "standard": "x",
                    "fields": [{"key": "K", "pattern": "[unclosed", "clause": "1"}],
                }
            )


class TestFieldEvaluation:
    def test_fully_compliant_has_no_blocker(self, gb, good_fields) -> None:
        findings = engine.evaluate_fields(good_fields, gb, MediaKind.IMAGE)
        assert not [f for f in findings if f.severity is Severity.BLOCKER]

    @pytest.mark.parametrize("missing", ["Label", "ContentProducer", "ProduceID"])
    def test_missing_required_is_blocker(self, gb, good_fields, missing: str) -> None:
        fields = dict(good_fields)
        del fields[missing]
        findings = engine.evaluate_fields(fields, gb, MediaKind.IMAGE)
        blockers = [f for f in findings if f.severity is Severity.BLOCKER and f.field == missing]
        assert blockers, f"{missing} 缺失必须判 blocker"
        assert blockers[0].fix_hint, "每个 blocker 必须给出可执行的修复建议"

    @pytest.mark.parametrize("bad_label", ["0", "2", "9"])
    def test_wrong_label_is_blocker(self, gb, good_fields, bad_label: str) -> None:
        fields = dict(good_fields, Label=bad_label)
        findings = engine.evaluate_fields(fields, gb, MediaKind.IMAGE)
        assert any(f.field == "Label" and f.severity is Severity.BLOCKER for f in findings)

    def test_empty_producer_is_blocker(self, gb, good_fields) -> None:
        fields = dict(good_fields, ContentProducer="")
        findings = engine.evaluate_fields(fields, gb, MediaKind.IMAGE)
        assert any(f.field == "ContentProducer" and f.severity is Severity.BLOCKER for f in findings)

    def test_chinese_producer_name_accepted(self, gb, good_fields) -> None:
        """国标写的是「名称**或**编码」，中文名称必须被接受。

        这是最容易造成大面积误报的一处：若只接受 ASCII，
        几乎所有中文创作者的合法素材都会被判 blocker。
        """
        for name in ("Neoma内容工作室", "某某工作室（北京）", "AI创作·小站", "001191330106MA2CFLDG4R"):
            fields = dict(good_fields, ContentProducer=name)
            findings = engine.evaluate_fields(fields, gb, MediaKind.IMAGE)
            assert not any(
                f.field == "ContentProducer" and f.severity is Severity.BLOCKER for f in findings
            ), f"合法名称被误判为 blocker：{name}"

    @pytest.mark.parametrize("bad", ["某某 工作室", "<script>", "  ", "a" * 65, "工作室\n第二行"])
    def test_producer_with_illegal_chars(self, gb, good_fields, bad: str) -> None:
        """空白、标记字符、超长、换行仍必须拦下。"""
        fields = dict(good_fields, ContentProducer=bad)
        findings = engine.evaluate_fields(fields, gb, MediaKind.IMAGE)
        assert any(
            f.field == "ContentProducer" and f.severity is Severity.BLOCKER for f in findings
        ), f"非法主体名未被拦下：{bad!r}"

    def test_reserved_code_is_info_not_blocker(self, gb, good_fields) -> None:
        """附录 E 未要求预留字段非空，因此缺失只能是 info。"""
        fields = dict(good_fields, ReservedCode1="", ReservedCode2="")
        findings = engine.evaluate_fields(fields, gb, MediaKind.IMAGE)
        assert not [f for f in findings if f.severity is Severity.BLOCKER and f.field.startswith("Reserved")]

    def test_propagator_missing_is_warn_only(self, gb, good_fields) -> None:
        fields = dict(good_fields)
        del fields["ContentPropagator"]
        findings = engine.evaluate_fields(fields, gb, MediaKind.IMAGE)
        sev = {f.severity for f in findings if f.field == "ContentPropagator"}
        assert Severity.BLOCKER not in sev

    def test_findings_sorted_by_severity(self, gb, good_fields) -> None:
        fields = dict(good_fields, Label="9", ContentProducer="")
        findings = engine.sort_findings(engine.evaluate_fields(fields, gb, MediaKind.IMAGE))
        if len(findings) > 1:
            order = [engine.SEVERITY_ORDER[f.severity] for f in findings]
            assert order == sorted(order)


class TestExplicitEvaluation:
    def _mark(self, **kwargs) -> ExplicitMark:
        base = {
            "kind": "badge",
            "rendered": True,
            "text": "人工智能生成合成",
            "bbox": (10, 10, 200, 60),
            "text_height_ratio": 0.06,
            "contrast_ratio": 12.0,
            "margin_ratio": 0.06,
            "position": "bottom-right",
            "region": "edge_corner",
        }
        base.update(kwargs)
        return ExplicitMark(**base)  # type: ignore[arg-type]

    def test_good_mark_passes(self, gb) -> None:
        findings = engine.evaluate_explicit(self._mark(), gb.explicit, MediaKind.IMAGE)
        assert not [f for f in findings if f.severity is Severity.BLOCKER]

    def test_missing_mark_is_blocker_when_required(self, gb) -> None:
        findings = engine.evaluate_explicit(
            ExplicitMark(kind="none", rendered=False), gb.explicit, MediaKind.IMAGE, required=True
        )
        assert findings[0].severity is Severity.BLOCKER

    def test_missing_mark_is_info_when_not_required(self, gb) -> None:
        findings = engine.evaluate_explicit(
            ExplicitMark(kind="none", rendered=False), gb.explicit, MediaKind.IMAGE, required=False
        )
        assert findings[0].severity is Severity.INFO

    def test_text_without_ai_token_is_blocker(self, gb) -> None:
        findings = engine.evaluate_explicit(
            self._mark(text="生成内容"), gb.explicit, MediaKind.IMAGE
        )
        assert any(f.severity is Severity.BLOCKER and "必备要素" in f.message for f in findings)

    def test_text_without_generation_token_is_blocker(self, gb) -> None:
        findings = engine.evaluate_explicit(self._mark(text="AI 制作"), gb.explicit, MediaKind.IMAGE)
        assert any(f.severity is Severity.BLOCKER and "必备要素" in f.message for f in findings)

    def test_small_text_is_blocker(self, gb) -> None:
        findings = engine.evaluate_explicit(
            self._mark(text_height_ratio=0.03), gb.explicit, MediaKind.IMAGE
        )
        assert any(f.severity is Severity.BLOCKER and "文字高度" in f.message for f in findings)

    def test_center_placement_is_blocker(self, gb) -> None:
        findings = engine.evaluate_explicit(
            self._mark(region="center"), gb.explicit, MediaKind.IMAGE
        )
        assert any(f.severity is Severity.BLOCKER and "边或角" in f.message for f in findings)

    def test_low_contrast_is_warn_not_blocker(self, gb) -> None:
        findings = engine.evaluate_explicit(
            self._mark(contrast_ratio=2.0), gb.explicit, MediaKind.IMAGE
        )
        sev = [f.severity for f in findings if "对比度" in f.message]
        assert sev == [Severity.WARN]

    def test_unmeasurable_height_is_unverifiable(self, gb) -> None:
        """无法测量时必须说「无法判定」，不能当通过也不能当违规。"""
        findings = engine.evaluate_explicit(
            self._mark(text_height_ratio=None), gb.explicit, MediaKind.IMAGE
        )
        assert any(f.severity is Severity.UNVERIFIABLE for f in findings)

    def test_video_unverified_start_frame_is_unverifiable(self, gb) -> None:
        findings = engine.evaluate_explicit(
            self._mark(start_frame=None, duration_s=2.5), gb.explicit, MediaKind.VIDEO
        )
        assert any(f.severity is Severity.UNVERIFIABLE and f.field == "ExplicitMark.start_frame" for f in findings)

    def test_video_short_duration_is_blocker(self, gb) -> None:
        findings = engine.evaluate_explicit(
            self._mark(start_frame=True, duration_s=1.0), gb.explicit, MediaKind.VIDEO
        )
        assert any(f.severity is Severity.BLOCKER and "2 秒" in f.message for f in findings)


class TestPlatformDeclaration:
    def test_declaration_emitted_once_per_rule(self, gb) -> None:
        wx = merge_platform(gb, "wechat")
        platform_rules = [f for f in wx.fields if f.source == "platform"]
        findings = engine.check_platform_declaration(wx, platform_rules)
        assert len(findings) == len(platform_rules)
        # 平台动作不可由文件元数据完成，必须明说
        for f in findings:
            assert "人工" in (f.actual or "") + (f.fix_hint or "")

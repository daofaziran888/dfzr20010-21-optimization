"""赛后成绩更正复核工作流测试。

覆盖：更正复核编号领取与接续、游标队列不重复点算、新版本取代旧编号、
争议未结挂起、确认后重算排名并留存更正轨迹、按复核编号重算、位置保持。
"""
from __future__ import annotations

import importlib
import os
import sys
from unittest.mock import patch

import pytest
from fastapi import HTTPException


@pytest.fixture
def fresh_store(tmp_path):
    """为每个测试创建独立的临时数据库（与 test_business 保持同样的重置方式）。"""
    db_path = str(tmp_path / "test.sqlite3")

    for key in list(sys.modules):
        if key.startswith("app.") or key == "app":
            del sys.modules[key]

    with patch.dict(os.environ, {"WORKBENCH_DB": db_path}):
        import app.store as mod_store
        mod_store.store = mod_store.Store()

        import app.services.base  # noqa: F401
        import app.services

        names = [
            "athlete", "award", "certificate", "contingency", "equipment",
            "legacy", "match_slot", "media_broadcast", "protest", "ranking",
            "referee", "score_entry", "score_correction", "sport_event",
            "summary", "team_roster", "timeline", "venue_plan", "volunteer",
        ]
        for n in names:
            importlib.reload(importlib.import_module(f"app.services.{n}"))
        importlib.reload(importlib.import_module("app.services"))

        yield mod_store.store


def _settle_seed_protests(event):
    """驳回并结案种子数据中该场次的未结申诉，使后续更正进入可处理状态。"""
    from app.services.protest import ProtestService
    from app.store import store

    protest_svc = ProtestService()
    with store.edit("protest"):
        for p in store.rows("protest"):
            if ((p.get("争议场次") or "").strip() == event
                    and p.get("status") in ("草稿", "待确认")):
                p["仲裁结果"] = "申诉驳回，维持原判"
    for p in store.cross_read("protest"):
        if ((p.get("争议场次") or "").strip() == event
                and p.get("status") in ("草稿", "待确认")):
            result, msg = protest_svc.run_action(p["id"], "仲裁申诉")
            assert result is not None, msg


def _publish_match(match_svc, *, settle_protests=True):
    match, _ = match_svc.create_entry({
        "所属赛项": "男子100米",
        "比赛时间": "2026-09-02",
        "对阵双方": "更正测试组",
        "场地名称": "田径场沙坑",
        "裁判安排": "孙裁判",
    })
    assert match is not None
    result, msg = match_svc.run_action(match["id"], "发布赛程")
    assert result is not None, msg
    if settle_protests:
        _settle_seed_protests("男子100米")


def _make_correction(svc, event, participant, score):
    entry, missing = svc.create_entry({
        "对应场次": event,
        "参赛方": participant,
        "更正后正式用时": score,
        "负责人": "复核席",
        "备注说明": "赛后正式用时补报",
    })
    assert entry is not None, missing
    return entry


class TestCorrectionReviewWorkflow:
    """完整叙事：9.93 v2 领取后被 9.89 v3 截胡，旧编号不能成榜。"""

    def test_stale_review_blocked_and_successor_completes_board(self, fresh_store):
        from app.services.match_slot import MatchSlotService
        from app.services.score_correction import ScoreCorrectionService
        from app.store import store

        _publish_match(MatchSlotService())
        svc = ScoreCorrectionService()

        # 复核员为第二页的一笔更正（王飞人 9.93）领取复核编号 -> CORR-0001，v2
        v2 = _make_correction(svc, "男子100米", "王飞人", "9.93")
        assert v2["生效版本"] == "v2"
        claimed = svc.claim_next()
        assert claimed is not None
        assert claimed["id"] == v2["id"]
        assert claimed["复核编号"] == "CORR-0001"
        assert claimed["status"] == "已领取"

        # 另一席补报同一选手 9.89 触发重算版本 -> v3，旧编号失效
        v3 = _make_correction(svc, "男子100米", "王飞人", "9.89")
        assert v3["生效版本"] == "v3"
        assert store.find("score_correction", v2["id"])["被取代"] is True

        # 排名员用旧编号办理：不能形成完整 v2 榜
        stale, stale_msg = svc.run_action(v2["id"], "确认更正")
        assert stale is None
        assert "接续" in stale_msg or "取代" in stale_msg

        # 必须取得接续编号才能确认
        successor = svc.claim_next()
        assert successor is not None
        assert successor["id"] == v3["id"]
        assert successor["复核编号"] == "CORR-0002"

        confirmed, msg = svc.run_action(v3["id"], "确认更正")
        assert confirmed is not None, msg
        assert confirmed["status"] == "已确认"

        # 成绩落到原办理位置（同一条成绩记录更新为 9.89/v3），并保留复核凭据
        score = next(
            s for s in store.cross_read("score_entry")
            if s["对应场次"] == "男子100米" and s["参赛方"] == "王飞人"
            and s["status"] == "已确认"
        )
        assert score["得分"] == "9.89"
        assert score["生效版本"] == "v3"
        assert score["关联复核编号"] == "CORR-0002"
        assert any(t["关联复核编号"] == "CORR-0002" for t in score["更正轨迹"])

        # 9.89 快于李快跑 10.02，王飞人保持第 1
        rankings = [
            r for r in store.cross_read("ranking")
            if r["计算依据"] == "男子100米"
        ]
        wang = next(r for r in rankings if r["排名规则"] == "王飞人")
        li = next(r for r in rankings if r["排名规则"] == "李快跑")
        assert wang["当前排名"] == "1"
        assert li["当前排名"] == "2"
        # 定案榜单可核对第几次更正使其进入当前名次
        assert wang["关联复核编号"] == "CORR-0002"
        assert wang["更正次数"] == 1
        assert wang["更正轨迹"][-1]["生效版本"] == "v3"
        assert wang["更正轨迹"][-1]["得分"] == "9.89"

        # 一笔待核更正即使换了相邻位置，也只交给排名员一次：
        # 队列不再返回已领取/已确认记录，下一笔领取是无关选手（此处已无该选手在途项）
        assert svc.claim_next() is None

    def test_unrelated_athlete_claimable_from_same_page(self, fresh_store):
        """再从原页继续领无关选手：同页其他选手的更正正常发放且编号接续。"""
        from app.services.match_slot import MatchSlotService
        from app.services.score_correction import ScoreCorrectionService

        _publish_match(MatchSlotService())
        svc = ScoreCorrectionService()

        _make_correction(svc, "男子100米", "王飞人", "9.93")
        _make_correction(svc, "男子100米", "李快跑", "10.00")

        first = svc.claim_next()
        second = svc.claim_next()
        assert first["参赛方"] == "王飞人"
        assert first["复核编号"] == "CORR-0001"
        assert second["参赛方"] == "李快跑"
        assert second["复核编号"] == "CORR-0002"
        # 已领取的不会再被点算
        assert svc.claim_next() is None


class TestReviewQueueCursor:
    def test_cursor_resumes_without_reprocessing(self, fresh_store):
        from app.services.match_slot import MatchSlotService
        from app.services.score_correction import ScoreCorrectionService

        _publish_match(MatchSlotService())
        svc = ScoreCorrectionService()
        for idx in range(5):
            _make_correction(svc, "男子100米", "王飞人", f"9.{90 + idx}")
        # 后建的取代先建的，只有最后一条 v6 仍可处理；再补一条无关选手
        _make_correction(svc, "男子100米", "李快跑", "10.01")

        page1, total1 = svc.review_queue(after_id=0, size=1)
        assert total1 == 2
        assert len(page1) == 1
        cursor = page1[-1]["id"]
        page2, total2 = svc.review_queue(after_id=cursor, size=1)
        assert total2 == 1
        assert page2[0]["id"] != page1[0]["id"]

        # 领取第一页那笔后，它不会再出现在任何游标页中
        svc.claim_next()
        again, _ = svc.review_queue(after_id=0, size=20)
        ids = {r["id"] for r in again}
        assert page1[0]["id"] not in ids

    def test_queue_only_returns_processable_group(self, fresh_store):
        """队列只发放本组（本场次）可处理成绩，并按场次过滤。"""
        from app.services.match_slot import MatchSlotService
        from app.services.score_correction import ScoreCorrectionService

        _publish_match(MatchSlotService())
        svc = ScoreCorrectionService()
        _make_correction(svc, "男子100米", "王飞人", "9.93")

        group_items, _ = svc.review_queue(after_id=0, event_name="男子100米")
        other_items, _ = svc.review_queue(after_id=0, event_name="女子跳远")
        assert len(group_items) == 1
        assert other_items == []

        claimed = svc.claim_next(event_name="男子100米")
        assert claimed is not None
        # 别的席次不能重复领取同一组
        with pytest.raises(HTTPException) as err:
            from app.routers.score_correction import claim_correction, ClaimQuery
            claim_correction(ClaimQuery(对应场次="男子100米"))
        assert err.value.status_code == 409


class TestDisputeHoldsCorrection:
    def test_unsettled_protest_keeps_correction_out_of_queue(self, fresh_store):
        from app.services.match_slot import MatchSlotService
        from app.services.protest import ProtestService
        from app.services.score_correction import ScoreCorrectionService
        from app.store import store

        # 先结案种子申诉，再人为开启一笔新的未结争议
        _publish_match(MatchSlotService())
        svc = ScoreCorrectionService()
        correction = _make_correction(svc, "男子100米", "王飞人", "9.93")

        protest_svc = ProtestService()
        protest, missing = protest_svc.create_entry({
            "申诉方": "北京队",
            "争议场次": "男子100米",
            "申诉理由": "成绩更正依据存疑",
        })
        assert protest is not None, missing

        # 争议未结期间登记的更正自动挂到原争议
        later = _make_correction(svc, "男子100米", "李快跑", "10.00")
        assert later["争议编号"] != ""

        # 申诉进入待确认（未结案），队列与领取都不应放行
        protest_svc.run_action(protest["id"], "提交确认")
        items, _ = svc.review_queue(after_id=0)
        assert items == []
        assert svc.claim_next() is None

        held = store.find("score_correction", correction["id"])
        assert held["争议编号"] != ""
        # 即便此前已领取，争议未结也不能凭该项办理名次
        held["复核编号"] = "CORR-9001"
        held["status"] = "已领取"
        blocked, blocked_msg = svc.run_action(held["id"], "确认更正")
        assert blocked is None
        assert "争议" in blocked_msg

        # 驳回结案后更正恢复可复核，保留原办理位置
        held["复核编号"] = ""
        held["status"] = "待确认"
        with store.edit("protest"):
            target = store.find("protest", protest["id"])
            target["仲裁结果"] = "申诉驳回，维持原判"
        dismissed, dismiss_msg = protest_svc.run_action(protest["id"], "仲裁申诉")
        assert dismissed is not None, dismiss_msg

        items_after, _ = svc.review_queue(after_id=0)
        assert {r["id"] for r in items_after} == {correction["id"], later["id"]}
        claim = svc.claim_next()
        assert claim is not None
        confirmed, msg = svc.run_action(claim["id"], "确认更正")
        assert confirmed is not None, msg

    def test_freeze_marks_correction_with_dispute_id(self, fresh_store):
        """申诉成立冻结时，更正保留原争议编号，不进入办理。"""
        from app.services.match_slot import MatchSlotService
        from app.services.protest import ProtestService
        from app.services.score_correction import ScoreCorrectionService
        from app.store import store

        _publish_match(MatchSlotService())
        svc = ScoreCorrectionService()
        correction = _make_correction(svc, "男子100米", "王飞人", "9.93")

        protest_svc = ProtestService()
        protest, _ = protest_svc.create_entry({
            "申诉方": "北京队",
            "争议场次": "男子100米",
            "申诉理由": "对手违例",
            "仲裁结果": "申诉成立，成绩无效",
        })
        protest_svc.run_action(protest["id"], "仲裁申诉")

        held = store.find("score_correction", correction["id"])
        assert held["争议编号"] == str(protest["id"])
        assert held["abnormal"] is True
        assert svc.claim_next() is None


class TestRecalcByReviewNumber:
    def test_recalc_consumes_review_number(self, fresh_store):
        from app.services.match_slot import MatchSlotService
        from app.services.score_correction import ScoreCorrectionService
        from app.store import store

        _publish_match(MatchSlotService())
        svc = ScoreCorrectionService()
        correction = _make_correction(svc, "男子100米", "王飞人", "10.20")
        claim = svc.claim_next()
        svc.run_action(claim["id"], "确认更正")

        # 未知编号 / 未确认编号都被拒绝
        assert svc.recalc_by_review_no("CORR-9999")[0] is None
        pending = _make_correction(svc, "男子100米", "李快跑", "10.30")
        pending_claim = svc.claim_next()
        assert pending_claim["id"] == pending["id"]
        rejected, rejected_msg = svc.recalc_by_review_no(pending_claim["复核编号"])
        assert rejected is None
        assert "尚未确认" in rejected_msg

        entry, message = svc.recalc_by_review_no(claim["复核编号"])
        assert entry is not None
        assert claim["复核编号"] in message

        ranking = next(
            r for r in store.cross_read("ranking")
            if r["计算依据"] == "男子100米" and r["排名规则"] == "王飞人"
        )
        # 10.20 慢于李快跑，名次降到第 2
        assert ranking["当前排名"] == "2"
        assert ranking["关联复核编号"] == claim["复核编号"]

    def test_follow_up_correction_keeps_other_member_position(self, fresh_store):
        """需要补交更正时，未受影响队员保留其原办理位置与复核编号。"""
        from app.services.match_slot import MatchSlotService
        from app.services.score_correction import ScoreCorrectionService
        from app.store import store

        _publish_match(MatchSlotService())
        svc = ScoreCorrectionService()

        first = _make_correction(svc, "男子100米", "王飞人", "9.90")
        claim1 = svc.claim_next()
        svc.run_action(claim1["id"], "确认更正")

        # 再补一次同一选手的更正
        second = _make_correction(svc, "男子100米", "王飞人", "9.80")
        claim2 = svc.claim_next()
        svc.run_action(claim2["id"], "确认更正")

        rankings = {
            r["排名规则"]: r
            for r in store.cross_read("ranking")
            if r["计算依据"] == "男子100米"
        }
        wang = rankings["王飞人"]
        li = rankings["李快跑"]
        assert wang["更正次数"] == 2
        assert [t["生效版本"] for t in wang["更正轨迹"]] == ["v2", "v3"]
        # 李快跑未被更正，保留原位置且不带入他人的复核编号
        assert li["当前排名"] == "2"
        assert li["更正次数"] == 0
        assert li["关联复核编号"] == ""


class TestCorrectionGuards:
    def test_cannot_create_without_confirmed_score(self, fresh_store):
        from app.services.score_correction import ScoreCorrectionService
        svc = ScoreCorrectionService()
        entry, missing = svc.create_entry({
            "对应场次": "男子100米",
            "参赛方": "赵跳跃",  # 该选手在本场次无已确认成绩
            "更正后正式用时": "9.99",
        })
        assert entry is None
        assert "没有可更正的已确认成绩" in missing[0]

    def test_invalid_score_rejected(self, fresh_store):
        from app.services.score_correction import ScoreCorrectionService
        svc = ScoreCorrectionService()
        entry, missing = svc.create_entry({
            "对应场次": "男子100米",
            "参赛方": "王飞人",
            "更正后正式用时": "not-a-number",
        })
        assert entry is None
        assert "不是有效数字" in missing[0]

    def test_confirm_without_claim_rejected(self, fresh_store):
        from app.services.match_slot import MatchSlotService
        from app.services.score_correction import ScoreCorrectionService

        _publish_match(MatchSlotService())
        svc = ScoreCorrectionService()
        correction = _make_correction(svc, "男子100米", "王飞人", "9.93")
        entry, msg = svc.run_action(correction["id"], "确认更正")
        assert entry is None
        assert "领取" in msg

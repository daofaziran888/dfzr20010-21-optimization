"""申诉处理领域服务：仲裁申诉后影响对应场次的成绩状态，冻结或解冻成绩记录。"""
from __future__ import annotations

from typing import Any

from app.services.base import BaseModuleService
from app.store import store


class ProtestService(BaseModuleService):
    MODULE = "protest"
    ENTITY = "申诉记录"
    OPERATION_TERM = "仲裁申诉"
    ACTION_HOLD = None
    LIST_FIELDS = ["申诉方", "争议场次", "申诉理由", "仲裁结果", "登记编号", "负责人", "生效版本", "备注说明"]
    REQUIRED_FIELDS = ["申诉方", "争议场次", "申诉理由"]
    STATUS_ORDER = ["草稿", "待确认", "已确认", "已撤回"]
    ACTION_RULES = {"仲裁申诉": "已确认", "提交确认": "待确认", "撤回记录": "已撤回"}
    NEGATIVE_ACTIONS = ["撤回记录"]

    def _cross_create_validate(self, values: dict[str, Any]) -> str | None:
        match_name = (values.get("争议场次") or "").strip()
        if match_name:
            match_slots = store.cross_read("match_slot")
            match = next((m for m in match_slots if str(m.get("id", "")) == match_name
                         or m.get("所属赛项") == match_name), None)
            if match is None:
                return f"争议场次「{match_name}」不存在"

        # 校验申诉方代表队存在
        protester = (values.get("申诉方") or "").strip()
        if protester:
            rosters = store.cross_read("team_roster")
            roster = next((r for r in rosters if r.get("代表队名称") == protester), None)
            if roster is None:
                return f"申诉方「{protester}」不是已注册的代表队"
            if roster.get("status") != "已确认":
                return f"申诉方「{protester}」代表队名册尚未审核"

        return None

    def _cross_action_validate(self, entry_id: int, action: str, entry: dict[str, Any]) -> str | None:
        if action == "仲裁申诉":
            match_name = (entry.get("争议场次") or "").strip()
            if match_name:
                match_slots = store.cross_read("match_slot")
                # 查找任意状态的场次（已确认或已撤回的都允许仲裁）
                any_match = next((m for m in match_slots
                                if m.get("所属赛项") == match_name), None)
                if any_match is None:
                    return f"争议场次「{match_name}」不存在"

            # 仲裁结果必填
            arbitration = (entry.get("仲裁结果") or "").strip()
            if not arbitration:
                return "仲裁申诉需填写仲裁结果"

        return None

    def _cross_action_post(self, entry_id: int, action: str, entry: dict[str, Any],
                           old_status: str) -> None:
        """仲裁申诉后处理：根据仲裁结果冻结/解冻成绩、调整场次状态。"""
        if action == "仲裁申诉":
            match_name = (entry.get("争议场次") or "").strip()
            arbitration = (entry.get("仲裁结果") or "").strip()
            protest_id = str(entry.get("id", entry_id))

            if "申诉成立" in arbitration or "改判" in arbitration:
                self._freeze_scores(match_name, protest_id)

            if "申诉驳回" in arbitration or "维持" in arbitration:
                self._unfreeze_scores(match_name, protest_id)

        if action == "提交确认":
            # 申诉立案：把该场次所有在途赛后更正挂到原争议，暂停复核
            match_name = (entry.get("争议场次") or "").strip()
            protest_id = str(entry.get("id", entry_id))
            with store.edit("score_correction"):
                for c in store.rows("score_correction"):
                    if ((c.get("对应场次") or "").strip() != match_name
                            or c.get("status") in ("已确认", "已撤回")
                            or c.get("被取代")):
                        continue
                    c["争议编号"] = protest_id
                    c["abnormal"] = True
                    c["备注说明"] = (
                        f"争议「{protest_id}」未结，更正保留在原争议中，暂不可复核"
                    )

    def _freeze_scores(self, match_name: str, protest_id: str) -> None:
        """冻结争议场次相关的成绩记录和场次状态。"""
        if not match_name:
            return
        with store.edit("match_slot"):
            match_slots = store.rows("match_slot")
            for m in match_slots:
                if m.get("所属赛项") == match_name and m.get("status") == "已确认":
                    m["status"] = "已撤回"
                    m["pending"] = False
                    m["abnormal"] = True
                    m["备注说明"] = f"申诉 {protest_id} 成立，场次待重排"

        with store.edit("score_entry"):
            score_entries = store.rows("score_entry")
            for se in score_entries:
                se_match = (se.get("对应场次") or "").strip()
                if se_match == match_name:
                    se["frozen_by_protest"] = protest_id
                    se["status"] = "已撤回"
                    se["abnormal"] = True
                    se["pending"] = False

        # 更新排名为异常
        with store.edit("ranking"):
            rankings = store.rows("ranking")
            for r in rankings:
                if (r.get("计算依据") or "").strip() == match_name:
                    r["abnormal"] = True
                    r["备注说明"] = f"申诉 {protest_id} 成立，排名待重算"

        # 该场次的赛后更正保留在原争议中，凭争议编号挂起，暂不可复核
        with store.edit("score_correction"):
            corrections = store.rows("score_correction")
            for c in corrections:
                if (c.get("对应场次") or "").strip() != match_name:
                    continue
                if c.get("status") in ("已确认", "已撤回"):
                    continue
                c["争议编号"] = protest_id
                c["abnormal"] = True
                c["备注说明"] = (
                    f"争议「{protest_id}」未结，更正保留在原争议中，暂不可复核"
                )

    def _unfreeze_scores(self, match_name: str, protest_id: str) -> None:
        """解冻：申诉驳回后恢复成绩和场次状态。"""
        if not match_name:
            return
        with store.edit("score_entry"):
            score_entries = store.rows("score_entry")
            for se in score_entries:
                se_match = (se.get("对应场次") or "").strip()
                if se_match == match_name and se.get("frozen_by_protest") == protest_id:
                    se.pop("frozen_by_protest", None)
                    se["status"] = "待确认"
                    se["abnormal"] = False
                    se["pending"] = True

        with store.edit("match_slot"):
            match_slots = store.rows("match_slot")
            for m in match_slots:
                if m.get("所属赛项") == match_name and m.get("status") == "已撤回":
                    m["status"] = "已确认"
                    m["abnormal"] = False
                    m["pending"] = False
                    m["备注说明"] = f"申诉 {protest_id} 驳回，场次已恢复"

        # 恢复排名为正常
        with store.edit("ranking"):
            rankings = store.rows("ranking")
            for r in rankings:
                if (r.get("计算依据") or "").strip() == match_name:
                    r["abnormal"] = False
                    r["备注说明"] = "申诉驳回，排名已恢复"

        # 争议结案后解除更正挂起，使其重新进入可处理队列
        with store.edit("score_correction"):
            corrections = store.rows("score_correction")
            for c in corrections:
                if (c.get("对应场次") or "").strip() != match_name:
                    continue
                if str(c.get("争议编号") or "") != str(protest_id):
                    continue
                c["争议编号"] = ""
                if not c.get("被取代"):
                    c["abnormal"] = False
                c["备注说明"] = f"争议「{protest_id}」已结案，更正恢复可复核"
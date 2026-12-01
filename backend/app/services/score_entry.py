"""成绩录入领域服务：录入成绩后自动触发排名重算。"""
from __future__ import annotations

from typing import Any

from app.services.base import BaseModuleService
from app.store import store


def version_index(version: Any) -> int:
    """从「v2」「v2.1」等生效版本中提取主版本序号，无法识别时按 1 处理。"""
    text = str(version or "").strip().lstrip("vV")
    head = text.split(".", 1)[0]
    return int(head) if head.isdigit() else 1


_TIMED_EVENT_KEYWORDS = ("跑", "接力", "游泳", "跳水", "米")


def event_sort_direction(event_name: str) -> bool:
    """排序方向：计时项目（跑/接力/游泳/跳水/以「米」计的径赛）用时越小越靠前返回
    False；跳远、铅球等成绩越大越靠前返回 True。"""
    if any(kw in event_name for kw in _TIMED_EVENT_KEYWORDS):
        return False
    return True


def rebuild_event_rankings(
    event_name: str,
    *,
    review_no: str = "",
    correction_version: str = "",
    participant: str = "",
) -> list[dict[str, Any]]:
    """根据当前已确认成绩重建某场次的排名，并持久化。

    当由更正确认触发时，传入 review_no（关联的更正复核编号）、
    correction_version（本次生效版本）和 participant（被更正选手），
    排名记录会保留完整的更正轨迹；未受影响的队员保留其原办理位置信息。
    """
    event_name = (event_name or "").strip()
    score_entries = [
        s for s in store.rows("score_entry")
        if s.get("status") == "已确认"
        and (s.get("对应场次") or "").strip() == event_name
    ]
    if not score_entries:
        return []

    reverse = event_sort_direction(event_name)
    ranked = sorted(
        score_entries,
        key=lambda x: float(str(x.get("得分", "0")).strip() or "0"),
        reverse=reverse,
    )

    affected = (participant or "").strip()
    # 先在排名事务外取一份旧排名快照，用于保留未受影响队员的原办理位置
    previous = {
        (r.get("排名规则") or "").strip(): r
        for r in store.cross_read("ranking")
        if (r.get("计算依据") or "").strip() == event_name
    }

    with store.edit("ranking"):
        rankings = store.rows("ranking")
        rankings[:] = [
            r for r in rankings
            if (r.get("计算依据") or "").strip() != event_name
        ]

        new_id = max((int(r.get("id", 0)) for r in rankings), default=0)
        for idx, se in enumerate(ranked):
            new_id += 1
            name = (se.get("参赛方") or "").strip()
            score = (se.get("得分") or "").strip()
            prior = previous.get(name, {})
            trail = list(prior.get("更正轨迹") or [])
            correction_count = int(prior.get("更正次数") or 0)
            linked_review = prior.get("关联复核编号") or ""
            effective_version = prior.get("生效版本") or "v1.0"
            remark = f"成绩录入后自动计算，得分={score}"

            if review_no and name == affected:
                # 仅被更正的选手追加轨迹并接续编号，其他队员保留原办理位置
                correction_count += 1
                trail.append({
                    "更正次数": correction_count,
                    "生效版本": correction_version or se.get("生效版本") or "v1.0",
                    "得分": score,
                    "关联复核编号": review_no,
                })
                linked_review = review_no
                effective_version = correction_version or effective_version
                remark = f"经更正复核 {review_no} 重算，第{correction_count}次更正，得分={score}"

            rankings.append({
                "id": new_id,
                "status": "已确认",
                "pending": False,
                "abnormal": False,
                "计算依据": event_name,
                "排名规则": name,
                "当前排名": str(idx + 1),
                "计算时间": "自动触发",
                "登记编号": f"RANK-{new_id:04d}",
                "负责人": "系统自动",
                "生效版本": effective_version,
                "备注说明": remark,
                "关联复核编号": linked_review,
                "更正次数": correction_count,
                "更正轨迹": trail,
            })

    # 回写成绩记录上的当前名次（显式嵌套事务，保证从其他模块触发时也能落库）
    with store.edit("score_entry"):
        entries = {int(s.get("id", 0)): s for s in store.rows("score_entry")}
        for idx, se in enumerate(ranked):
            target = entries.get(int(se.get("id", 0)))
            if target is not None:
                target["排名"] = str(idx + 1)

    return ranked


class ScoreEntryService(BaseModuleService):
    MODULE = "score_entry"
    ENTITY = "成绩记录"
    OPERATION_TERM = "录入成绩"
    ACTION_HOLD = None
    LIST_FIELDS = ["对应场次", "参赛方", "得分", "排名", "登记编号", "负责人", "生效版本", "备注说明"]
    REQUIRED_FIELDS = ["对应场次", "参赛方", "得分"]
    STATUS_ORDER = ["草稿", "待确认", "已确认", "已撤回"]
    ACTION_RULES = {"录入成绩": "已确认", "提交确认": "待确认", "撤回记录": "已撤回"}
    NEGATIVE_ACTIONS = ["撤回记录"]

    def _cross_create_validate(self, values: dict[str, Any]) -> str | None:
        match_name = (values.get("对应场次") or "").strip()
        if match_name:
            match_slots = store.cross_read("match_slot")
            match = next((m for m in match_slots if str(m.get("id", "")) == match_name
                         or m.get("所属赛项") == match_name), None)
            if match is None:
                return f"对应场次「{match_name}」不存在"

        # 校验参赛方是否有合法运动员
        participant = (values.get("参赛方") or "").strip()
        if participant:
            athletes = store.cross_read("athlete")
            athlete_match = next(
                (a for a in athletes
                 if (a.get("姓名") or "").strip() == participant
                 and a.get("status") == "已确认"),
                None
            )
            if athlete_match is None:
                return f"参赛方「{participant}」不存在或尚未确认"

        # 校验得分是否为有效数字
        score = (values.get("得分") or "").strip()
        if score:
            try:
                float(score)
            except ValueError:
                return f"得分「{score}」不是有效数字"

        return None

    def _cross_action_validate(self, entry_id: int, action: str, entry: dict[str, Any]) -> str | None:
        if action == "录入成绩":
            # Check if entry has been frozen by protest action
            if entry.get("frozen_by_protest"):
                return f"成绩记录已被申诉「{entry.get('frozen_by_protest')}」冻结，无法修改"

            match_name = (entry.get("对应场次") or "").strip()
            if match_name:
                match_slots = store.cross_read("match_slot")
                confirmed_matches = [m for m in match_slots
                                    if m.get("status") == "已确认"
                                    and (m.get("所属赛项") == match_name
                                         or str(m.get("id")) == match_name
                                         or m.get("对阵双方") == match_name)]
                if not confirmed_matches:
                    any_matches = [m for m in match_slots
                                  if m.get("所属赛项") == match_name]
                    if not any_matches:
                        return f"对应场次「{match_name}」不存在"
                    else:
                        return f"对应场次「{match_name}」尚未发布赛程"

            # 校验选手是否属于该赛项
            if match_name:
                participant = (entry.get("参赛方") or "").strip()
                if participant:
                    athletes = store.cross_read("athlete")
                    athlete = next(
                        (a for a in athletes
                         if (a.get("姓名") or "").strip() == participant),
                        None
                    )
                    if athlete:
                        athlete_event = (athlete.get("报名项目") or "").strip()
                        if athlete_event and athlete_event != match_name:
                            return f"运动员「{participant}」报名项目为「{athlete_event}」，与场次「{match_name}」不匹配"

        return None

    def _cross_action_post(self, entry_id: int, action: str, entry: dict[str, Any],
                           old_status: str) -> None:
        """成绩确认后自动触发排名重算。"""
        if action == "录入成绩":
            match_name = (entry.get("对应场次") or "").strip()
            if match_name:
                self._trigger_ranking_recalc(match_name)

    def _trigger_ranking_recalc(self, event_name: str) -> None:
        """根据当前确认成绩重新计算并更新排名记录。"""
        rebuild_event_rankings(event_name)

"""赛后成绩更正领域服务。

更正复核编号（CORR 编号）在复核员领取时分配，是排名重算消费的接续凭据：
- 同一选手在同一场次出现新版本更正时，旧版本（无论是否已领取）立即被取代，
  持有旧复核编号的确认请求被拒绝，必须领取新版本的接续编号后才能确认；
- 争议未结（存在草稿/待确认申诉）的更正保留在原争议中，不进入可处理队列；
- 复核队列按稳定 id 游标接续，已领取/已处理的记录不会因翻页或相邻位置变动
  而第二次交给排名员。
"""
from __future__ import annotations

from typing import Any

from app.services.base import BaseModuleService
from app.services.score_entry import rebuild_event_rankings, version_index
from app.store import store

# 已领取但尚未确认，仍属于待办状态
CLAIMED_STATUS = "已领取"
LIVE_STATUSES = ("待确认", CLAIMED_STATUS)
UNSETTLED_PROTEST_STATUSES = ("草稿", "待确认")


class ScoreCorrectionService(BaseModuleService):
    MODULE = "score_correction"
    ENTITY = "成绩更正"
    OPERATION_TERM = "确认更正"
    ACTION_HOLD = None
    LIST_FIELDS = [
        "对应场次", "参赛方", "原正式用时", "更正后正式用时", "生效版本",
        "复核编号", "争议编号", "登记编号", "负责人", "备注说明",
    ]
    REQUIRED_FIELDS = ["对应场次", "参赛方", "更正后正式用时"]
    STATUS_ORDER = ["草稿", "待确认", "已领取", "已确认", "已撤回"]
    ACTION_RULES = {
        "提交确认": "待确认",
        "确认更正": "已确认",
        "撤回记录": "已撤回",
    }
    NEGATIVE_ACTIONS = ["撤回记录"]

    # ------------------------------------------------------------------ 创建
    def _cross_create_validate(self, values: dict[str, Any]) -> str | None:
        event_name = (values.get("对应场次") or "").strip()
        participant = (values.get("参赛方") or "").strip()
        new_score = (values.get("更正后正式用时") or "").strip()

        if event_name:
            events = store.cross_read("sport_event")
            event = next((e for e in events if e.get("项目名称") == event_name), None)
            if event is None:
                return f"对应场次「{event_name}」不存在"

        if participant:
            athletes = store.cross_read("athlete")
            athlete = next(
                (a for a in athletes
                 if (a.get("姓名") or "").strip() == participant
                 and a.get("status") == "已确认"),
                None,
            )
            if athlete is None:
                return f"参赛方「{participant}」不存在或尚未确认"

        if new_score:
            try:
                float(new_score)
            except ValueError:
                return f"更正后正式用时「{new_score}」不是有效数字"

        # 赛后更正必须针对该场次当前已确认的本组成绩
        if event_name and participant:
            current = self._current_score(event_name, participant)
            if current is None:
                return (f"参赛方「{participant}」在场次「{event_name}」"
                        "没有可更正的已确认成绩")
        return None

    def _cross_create_post(self, entry: dict[str, Any], values: dict[str, Any]) -> None:
        event_name = (entry.get("对应场次") or "").strip()
        participant = (entry.get("参赛方") or "").strip()
        rows = store.rows(self.MODULE)
        current = self._current_score(event_name, participant)

        # 新版本号接续该选手在本场次的成绩版本与历次更正
        next_index = version_index(current.get("生效版本") if current else "v1")
        for prior in rows:
            if prior is entry:
                continue
            if ((prior.get("对应场次") or "").strip() == event_name
                    and (prior.get("参赛方") or "").strip() == participant):
                next_index = max(next_index, int(prior.get("版本序号") or 0))
        next_index += 1

        entry["版本序号"] = next_index
        entry["生效版本"] = f"v{next_index}"
        entry["原正式用时"] = (current.get("得分") if current else "") or ""
        entry["原成绩记录"] = current.get("id") if current else None
        entry["复核编号"] = ""
        entry["争议编号"] = ""
        entry["被取代"] = False
        entry["登记编号"] = f"SCCR-{int(entry['id']):04d}"

        # 同选手的旧版本立即失效：已交接的旧复核编号不再可确认，须改领接续编号
        for prior in rows:
            if prior is entry:
                continue
            if ((prior.get("对应场次") or "").strip() == event_name
                    and (prior.get("参赛方") or "").strip() == participant
                    and prior.get("status") in LIVE_STATUSES
                    and not prior.get("被取代")):
                prior["被取代"] = True
                prior["abnormal"] = True
                prior["备注说明"] = (
                    f"已被第 {next_index} 次更正（{entry['生效版本']}）取代，"
                    f"原复核编号 {prior.get('复核编号') or '未领取'} 失效，须领取接续编号"
                )

        # 争议未结的用时保留在原争议中，不参与复核办理
        dispute = self._unsettled_protest(event_name)
        if dispute is not None:
            entry["争议编号"] = str(dispute.get("登记编号") or dispute.get("id"))
            entry["abnormal"] = True
            entry["备注说明"] = (
                f"争议「{entry['争议编号']}」未结，更正保留在原争议中，暂不可复核"
            )

        # 登记即入复核队列
        entry["status"] = "待确认"
        entry["pending"] = True

    # ------------------------------------------------------------------ 动作
    def _cross_action_validate(self, entry_id: int, action: str,
                               entry: dict[str, Any]) -> str | None:
        if action == "提交确认":
            if entry.get("被取代"):
                return "该更正已被新版本取代，无法再提交复核"
            return None

        if action == "确认更正":
            review_no = (entry.get("复核编号") or "").strip()
            # 争议优先：无论是否已领取编号，争议未结都不能凭该项办理名次
            event_name = (entry.get("对应场次") or "").strip()
            held_dispute = str(entry.get("争议编号") or "").strip()
            if held_dispute:
                return f"争议「{held_dispute}」尚未结案，不能凭该项更正办理名次"
            dispute = self._unsettled_protest(event_name)
            if dispute is not None:
                dispute_no = dispute.get("登记编号") or dispute.get("id")
                return f"争议「{dispute_no}」尚未结案，不能凭该项更正办理名次"
            if not review_no:
                return "尚未领取更正复核编号，须先领取后再确认"
            if entry.get("被取代"):
                return (
                    f"复核编号 {review_no} 对应的 {entry.get('生效版本')} 已被新版本取代，"
                    "不能形成完整榜单；请领取新版本的接续复核编号后再确认"
                )
            newer = self._newer_live_correction(entry)
            if newer is not None:
                return (
                    f"存在更新的可处理更正 {newer.get('生效版本')}（"
                    f"复核编号 {newer.get('复核编号') or '未领取'}），请用接续编号确认"
                )
        return None

    def _cross_action_post(self, entry_id: int, action: str, entry: dict[str, Any],
                           old_status: str) -> None:
        if action != "确认更正":
            return
        event_name = (entry.get("对应场次") or "").strip()
        participant = (entry.get("参赛方") or "").strip()
        new_score = (entry.get("更正后正式用时") or "").strip()
        review_no = (entry.get("复核编号") or "").strip()
        version = (entry.get("生效版本") or "").strip()

        # 1. 落到该选手当前确认成绩上（原办理位置的记录被更新，而非新增一条）
        with store.edit("score_entry"):
            current = self._current_score(event_name, participant)
            if current is not None:
                current["得分"] = new_score
                current["生效版本"] = version
                current["关联复核编号"] = review_no
                trail = list(current.get("更正轨迹") or [])
                trail.append({
                    "更正次数": int(entry.get("版本序号") or 1),
                    "生效版本": version,
                    "得分": new_score,
                    "关联复核编号": review_no,
                    "复核记录": entry.get("登记编号"),
                })
                current["更正轨迹"] = trail
                current["备注说明"] = (
                    f"赛后更正 {entry.get('登记编号')}（复核编号 {review_no}）生效"
                )

        # 2. 同选手其余在途更正全部作废，确保只交给排名员办理一次
        for other in store.rows(self.MODULE):
            if other is entry or other.get("被取代"):
                continue
            if ((other.get("对应场次") or "").strip() == event_name
                    and (other.get("参赛方") or "").strip() == participant
                    and other.get("status") in LIVE_STATUSES):
                other["被取代"] = True
                other["abnormal"] = True
                other["备注说明"] = (
                    f"已由复核编号 {review_no} 确认的 {version} 办结，不再重复办理"
                )

        # 3. 排名计算接口消费关联的更正复核编号，重算对应场次
        rebuild_event_rankings(
            event_name,
            review_no=review_no,
            correction_version=version,
            participant=participant,
        )

    # ------------------------------------------------------------------ 领取
    def claim_next(self, event_name: str | None = None) -> dict[str, Any] | None:
        """领取当前可处理的下一笔更正并分配更正复核编号。

        只发放「待确认、未被取代、无未结争议」的记录；已领取记录不会再次发放，
        因而即使相邻位置变化，一笔更正只会交给排名员一次。
        """
        with store.edit(self.MODULE):
            rows = store.rows(self.MODULE)
            candidate = None
            for row in sorted(rows, key=lambda r: int(r.get("id", 0))):
                if not self._is_processable(row, event_name):
                    continue
                candidate = row
                break
            if candidate is None:
                return None

            seq = 0
            for row in rows:
                review_no = str(row.get("复核编号") or "")
                if review_no.startswith("CORR-"):
                    suffix = review_no.split("CORR-", 1)[1]
                    if suffix.isdigit():
                        seq = max(seq, int(suffix))
            seq += 1
            candidate["复核编号"] = f"CORR-{seq:04d}"
            candidate["status"] = CLAIMED_STATUS
            candidate["pending"] = True
            candidate["abnormal"] = bool(candidate.get("争议编号"))
            return candidate

    # ------------------------------------------------------------- 复核游标
    def review_queue(self, *, after_id: int = 0, event_name: str | None = None,
                     size: int = 20) -> tuple[list[dict[str, Any]], int]:
        """按稳定 id 游标返回可处理更正，调用方用最后一条 id 接续下一页。"""
        rows = []
        for row in sorted(store.cross_read(self.MODULE), key=lambda r: int(r.get("id", 0))):
            if int(row.get("id", 0)) <= after_id:
                continue
            if not self._is_processable(row, event_name):
                continue
            rows.append(row)
        return rows[:size], len(rows)

    def find_by_review_no(self, review_no: str) -> dict[str, Any] | None:
        review_no = (review_no or "").strip()
        return next(
            (row for row in store.cross_read(self.MODULE)
             if (row.get("复核编号") or "").strip() == review_no),
            None,
        )

    def recalc_by_review_no(self, review_no: str) -> tuple[dict[str, Any] | None, str]:
        """排名计算接口按更正复核编号重算对应场次。"""
        entry = self.find_by_review_no(review_no)
        if entry is None:
            return None, f"更正复核编号「{review_no}」不存在"
        if entry.get("status") != "已确认":
            return None, (
                f"复核编号「{review_no}」对应更正尚未确认（当前状态："
                f"{entry.get('status')}），不能触发排名重算"
            )
        event_name = (entry.get("对应场次") or "").strip()
        rebuild_event_rankings(
            event_name,
            review_no=review_no,
            correction_version=(entry.get("生效版本") or "").strip(),
            participant=(entry.get("参赛方") or "").strip(),
        )
        return entry, f"场次「{event_name}」已按复核编号 {review_no} 重算"

    # ------------------------------------------------------------------ 辅助
    def _is_processable(self, row: dict[str, Any],
                        event_name: str | None = None) -> bool:
        """一笔更正当前是否可送复核：待确认、未被取代、不属本组过滤范围，
        且既无挂起的争议编号，也不存在未结案的同场次申诉。"""
        if row.get("status") != "待确认" or row.get("被取代"):
            return False
        if event_name and (row.get("对应场次") or "").strip() != event_name.strip():
            return False
        if str(row.get("争议编号") or "").strip():
            return False
        if self._unsettled_protest((row.get("对应场次") or "").strip()) is not None:
            return False
        return True

    def _current_score(self, event_name: str, participant: str) -> dict[str, Any] | None:
        return next(
            (s for s in store.cross_read("score_entry")
             if s.get("status") == "已确认"
             and (s.get("对应场次") or "").strip() == event_name
             and (s.get("参赛方") or "").strip() == participant),
            None,
        )

    def _unsettled_protest(self, event_name: str) -> dict[str, Any] | None:
        return next(
            (p for p in store.cross_read("protest")
             if (p.get("争议场次") or "").strip() == event_name
             and p.get("status") in UNSETTLED_PROTEST_STATUSES),
            None,
        )

    def _newer_live_correction(self, entry: dict[str, Any]) -> dict[str, Any] | None:
        event_name = (entry.get("对应场次") or "").strip()
        participant = (entry.get("参赛方") or "").strip()
        current_index = int(entry.get("版本序号") or 0)
        return next(
            (other for other in store.rows(self.MODULE)
             if other is not entry
             and (other.get("对应场次") or "").strip() == event_name
             and (other.get("参赛方") or "").strip() == participant
             and int(other.get("版本序号") or 0) > current_index
             and other.get("status") in LIVE_STATUSES
             and not other.get("被取代")),
            None,
        )

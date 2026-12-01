"""领域服务注册表：通用资源路由按模块 key 分派到独立业务服务。"""
from __future__ import annotations

from app.services.base import BaseModuleService
from app.services.sport_event import SportEventService
from app.services.venue_plan import VenuePlanService
from app.services.match_slot import MatchSlotService
from app.services.team_roster import TeamRosterService
from app.services.athlete import AthleteService
from app.services.referee import RefereeService
from app.services.score_entry import ScoreEntryService
from app.services.score_correction import ScoreCorrectionService
from app.services.ranking import RankingService
from app.services.protest import ProtestService
from app.services.award import AwardService
from app.services.timeline import TimelineService
from app.services.equipment import EquipmentService
from app.services.volunteer import VolunteerService
from app.services.media_broadcast import MediaBroadcastService
from app.services.contingency import ContingencyService
from app.services.certificate import CertificateService
from app.services.summary import SummaryService
from app.services.legacy import LegacyService

SERVICES: dict[str, BaseModuleService] = {
    "sport_event": SportEventService(),
    "venue_plan": VenuePlanService(),
    "match_slot": MatchSlotService(),
    "team_roster": TeamRosterService(),
    "athlete": AthleteService(),
    "referee": RefereeService(),
    "score_entry": ScoreEntryService(),
    "score_correction": ScoreCorrectionService(),
    "ranking": RankingService(),
    "protest": ProtestService(),
    "award": AwardService(),
    "timeline": TimelineService(),
    "equipment": EquipmentService(),
    "volunteer": VolunteerService(),
    "media_broadcast": MediaBroadcastService(),
    "contingency": ContingencyService(),
    "certificate": CertificateService(),
    "summary": SummaryService(),
    "legacy": LegacyService(),
}


def service_for(module: str) -> BaseModuleService | None:
    return SERVICES.get(module)

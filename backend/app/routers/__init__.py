"""业务路由汇总：所有模块共用一套资源路由，由领域服务完成分派。"""
from __future__ import annotations

from app.routers import resource, score_correction

# 固定前缀的更正复核路由先注册，避免与通用动态路由产生歧义
ROUTERS = [score_correction, resource]

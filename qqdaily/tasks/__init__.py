"""日常任务注册表与查询辅助函数。"""

from __future__ import annotations

from .add_friend import AddFriendTask
from .base import (
    BaseTask,
    TaskContext,
    TaskResult,
    TaskStatus,
    parse_qzone_callback,
)
from .big_vip import BigVipTask
from .bodian import BodianTask
from .napcat_social import CardLikeTask, FriendFireTask
from .pet_qzone import PetTask
from .placeholders import create_placeholder_tasks
from .qq_level import TiDailySignTask, fetch_qq_level
from .qq_music import QQMusicTask
from .qun_checkin import QunCheckinTask
from .qzone_browse import QzoneBrowseTask
from .qzone_checkin import QzoneCheckinTask
from .qzone_like import QzoneLikeTask
from .qzone_publish import QzonePublishTask, delete_post
from .qzone_visit import QzoneVisitTask
from .vip_diamond import TencentVideoTask, VipSignTask, YellowDiamondTask
from .welfare import WelfareTask

ALL_TASKS: list[BaseTask] = [
    # 空间与等级日签
    QzoneCheckinTask(),
    TiDailySignTask(),
    QzonePublishTask(),
    QzoneLikeTask(),
    QzoneVisitTask(),
    QzoneBrowseTask(),
    # 音乐与加速
    QQMusicTask(),
    BodianTask(),
    # 会员、福利与影视
    WelfareTask(),
    VipSignTask(),
    BigVipTask(),
    YellowDiamondTask(),
    TencentVideoTask(),
    # 互动与社群
    CardLikeTask(),
    FriendFireTask(),
    PetTask(),
    QunCheckinTask(),
    AddFriendTask(),
    # 纯手Q小程序容器受限只读卡片
    *create_placeholder_tasks(),
]

TASK_REGISTRY: dict[str, BaseTask] = {task.key: task for task in ALL_TASKS}


def get_task(key: str) -> BaseTask:
    task = TASK_REGISTRY.get(key)
    if not task:
        raise KeyError(f"未知任务标识: {key}")
    return task


def list_tasks(implemented_only: bool = False) -> list[BaseTask]:
    if implemented_only:
        return [t for t in ALL_TASKS if t.implemented]
    return list(ALL_TASKS)


__all__ = [
    "ALL_TASKS",
    "TASK_REGISTRY",
    "BaseTask",
    "TaskContext",
    "TaskResult",
    "TaskStatus",
    "delete_post",
    "fetch_qq_level",
    "get_task",
    "list_tasks",
    "parse_qzone_callback",
]

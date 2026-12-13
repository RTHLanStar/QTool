"""受限于腾讯客户端原生协议、纯 PC Web 无法直接调用的只读说明卡片。"""

from __future__ import annotations

from .base import BaseTask, TaskContext, TaskResult


class _RestrictedTaskCard(BaseTask):
    """只读受限任务说明卡片（implemented=False，不执行任何写入请求）。"""

    implemented = False
    needs_browser = False

    def __init__(self, key: str, name: str, icon: str, phase: str, note: str):
        self.key = key
        self.name = name
        self.icon = icon
        self.phase = phase
        self.risk_note = note

    def run(self, ctx: TaskContext) -> TaskResult:
        return TaskResult(
            task_key=self.key,
            task_name=self.name,
            status="not_implemented",
            message=f"[{self.phase}] {self.name}当前无法在纯 PC Web 环境下自动执行（{self.risk_note}）",
        )


def create_placeholder_tasks() -> list[BaseTask]:
    """返回仍受限于手Q原生容器、无法在 PC 桌面调用的只读说明卡片。"""
    return [
        _RestrictedTaskCard(
            key="miniapp",
            name="QQ小程序任务",
            icon="🎮",
            phase="受限",
            note="依赖手Q原生 MiniApp 容器，桌面端与 NapCat 均无法打开上报",
        ),
    ]

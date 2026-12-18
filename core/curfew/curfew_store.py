"""所有账号共用一个宵禁文件，按保存顺序写入。"""

import asyncio
import copy
from pathlib import Path
from typing import Any

from astrbot.api import logger

from ...utils import load_json, save_json_async


class CurfewStore:
    """负责宵禁任务数据的统一持久化"""

    def __init__(self, file: Path):
        self.file = file
        self._lock = asyncio.Lock()
        # {"bot_id": {"group_id": {"start_time", "end_time", "active"}}}
        self.data: dict[str, dict[str, dict[str, Any]]] = {}

    def load(self) -> dict[str, dict]:
        data = load_json(self.file, {})
        self.data = data if isinstance(data, dict) else {}
        return self.data

    async def save_async(self):
        async with self._lock:
            try:
                await save_json_async(self.file, copy.deepcopy(self.data))
            except OSError as e:
                logger.error(f"保存宵禁任务数据失败: {e}", exc_info=True)

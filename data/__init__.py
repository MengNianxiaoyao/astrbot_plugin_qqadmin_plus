"""群配置存储：每个账号一个 SQLite（data/<bot QQ>/groups.db）+ 账号名单 JSON。

跟随默认设计（新人必读）：
- 无行 = 跟随默认：get_group_snapshot 返回该账号有效默认模板的深拷贝。
- 有效默认模板 = 账号默认模板（account_default 表）→ 全局 default_cfg。
- 有行必带 __follow_default__=False = 显式独立配置。
- 不按值比较（显式值恰好等于默认值也不算跟随）；历史无 marker 行
  只在 init 一次性迁移时按值判定，之后不再使用。
- 读：get/get_group_snapshot（快照按默认模板补齐字段，不写回）；
  写：set/replace_group/add；删：delete_group/follow_default。
- 默认模板：全局 default_cfg + 每账号一份 account_default，账号模板缺省回退全局。

子模块：group_db.QQAdminDB / global_list.QQAdminGlobalList。
"""

from .global_list import QQAdminGlobalList
from .group_db import QQAdminDB

__all__ = ["QQAdminDB", "QQAdminGlobalList"]

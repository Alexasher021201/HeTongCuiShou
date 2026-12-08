# -*- coding: utf-8 -*-
"""对外形态适配层（2026-12-07）

内核只有一份（registry + dispatch），适配器只是"把外面的协议翻译成 `dispatch.call`"。
所以 HTTP / MCP / A2A 三种入口的行为天然逐字一致 —— 不需要对账，因为不存在第二份实现。
"""

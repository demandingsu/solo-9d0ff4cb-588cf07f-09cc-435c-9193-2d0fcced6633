"""闭馆巡查 · 展厅查空与复查判定服务。

模块划分：
- ``timeutil``  实际时刻的解析与排序键
- ``db``        SQLite 连接、建表、演示数据
- ``adjudication``  事件回放 / 全量重判核心（纯计算，可脱离 HTTP 测试）
- ``service``   用例层：登记记录、补登申请与生效、重置
- ``schemas``   Pydantic 请求模型
- ``main``      FastAPI 路由与 /docs 演示入口
"""

__version__ = "1.0.0"

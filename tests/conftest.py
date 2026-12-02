"""pytest 公共配置：测试前把默认数据库指到 /tmp，避免在仓库里留库。"""

import os

os.environ.setdefault("MUSEUM_DB", "/tmp/museum-patrol-pytest-default.db")

"""Backend test package."""

import os
import tempfile

# 测试进程一 import 本包就隔离运行时数据落点，避免回归用例把测试会话与假图写进
# 前端可见的 sessions/ 与 data/dish_assets.json。产品行为不受影响，详见模块注释。
#
# 日志同样要隔离：`infrastructure.paths.LOG_DIR` 在 import 时就定死，只有 run_all.py
# 会设 CHEF_LOG_DIR。于是单独跑某个用例（`python -m unittest tests.api.test_sse_contract`）
# 会把 agent_trace.jsonl / app.log 写进真实用户日志目录，把真实观测数据搅浑。
# 这里用 setdefault：run_all.py 已显式指定路径时不覆盖。
os.environ.setdefault(
    "CHEF_LOG_DIR", os.path.join(tempfile.mkdtemp(prefix="xiaoshan-test-logs-"), "logs")
)

from ._runtime_isolation import install as _install_runtime_isolation  # noqa: E402

_install_runtime_isolation()

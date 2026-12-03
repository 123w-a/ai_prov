"""Backend test package."""

import os
import tempfile

# 模型配置用测试占位值隔离：CI / 干净环境没有 .env，而 agent.graph 在模块导入时
# 会构建 LLM、部分用例也会实例化模型；没有配置会走 fail-fast。测试一律不调用
# 真实模型，只需要可构造的占位配置。setdefault 不覆盖真实环境或 CI secrets。
for _key, _value in {
    "CHAT_API_KEY": "test-chat-key",
    "CHAT_BASE_URL": "https://api.test.invalid/v1",
    "CHAT_MODE_NAME": "test-chat-model",
    "DEEPSEEK_API_KEY": "test-deepseek-key",
    "DEEPSEEK_BASE_URL": "https://api.deepseek.com",
    "DEEPSEEK_MODE_NAME": "deepseek-chat",
    "MIMO_API_KEY": "test-mimo-key",
    "MIMO_BASE_URL": "http://127.0.0.1:3050/v1",
    "MIMO_MODE_NAME": "test-mimo-model",
}.items():
    os.environ.setdefault(_key, _value)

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

# 断点库同理，但更早：`agent.graph` 在**模块导入时**就 `sqlite3.connect(CHECKPOINT_DB)`
# 并跑 `SqliteSaver.setup()`（会建表写盘）。`_runtime_isolation` 的钩子是导入后改常量，
# 对这条导入期连接无效，所以测试进程会直接打开真实的 resources/checkpoint.db。
# 2026-11-04 实测：单跑 SSE 契约用例时唯一一条 sqlite 连接就指向项目内真实断点库，
# 且连接不关闭，退出时报 ResourceWarning: unclosed database。
# 这里用 setdefault，外部显式指定 CHEF_CHECKPOINT_DB 时不覆盖。
os.environ.setdefault(
    "CHEF_CHECKPOINT_DB",
    os.path.join(tempfile.mkdtemp(prefix="xiaoshan-test-ckpt-"), "checkpoint.db"),
)

from ._runtime_isolation import install as _install_runtime_isolation  # noqa: E402

_install_runtime_isolation()

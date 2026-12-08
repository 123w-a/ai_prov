"""Backend test package."""

import atexit
import os
import shutil
import tempfile

# --- 测试临时目录落点 ---------------------------------------------------------
# 为什么不直接用 tempfile.mkdtemp()：在受限环境（无法写 %LOCALAPPDATA%\Temp，
# 会 PermissionError）下，Python 的候选清单一路滑到最后一项——当前工作目录，
# 于是每跑一次测试就在项目根留下 xiaoshan-test-logs/-ckpt/-tests 三个空壳目录。
# 2026-12-05 实测：项目根积了 73 个，且没有任何清理机制，跑一次多三个。
# 这里显式挑一个「真能写文件」的落点（不是 os.access 猜的），并按进程登记退出
# 自删，让临时目录既不落进项目根、也不会长期驻留。


def _writable(path: str) -> bool:
    """真的建一个探针文件判断可写，避免 os.access 在 Windows 上误判。"""
    try:
        os.makedirs(path, exist_ok=True)
        probe = os.path.join(path, ".probe-%d" % os.getpid())
        with open(probe, "wb") as handle:
            handle.write(b"x")
        os.remove(probe)
        return True
    except OSError:
        return False


def _pick_tmp_base() -> tuple[str, bool]:
    """返回 (落点, 是否由本进程新建)。"""
    candidates = [
        os.environ.get("CHEF_TEST_TMP_DIR"),
        os.environ.get("TEMP"),
        os.environ.get("TMP"),
        os.environ.get("TMPDIR"),
        os.path.join(os.environ.get("LOCALAPPDATA") or "", "Temp"),
        os.path.join(os.environ.get("SYSTEMROOT") or "", "Temp"),
    ]
    for raw in candidates:
        if not raw:
            continue
        base = os.path.join(raw, "xiaoshan-tests")
        existed = os.path.isdir(base)
        if _writable(base):
            return base, not existed
    # 系统临时目录全写不了时退到项目内；.tmp-* 已在 .gitignore 里。
    base = os.path.join(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))), ".tmp-tests"
    )
    existed = os.path.isdir(base)
    os.makedirs(base, exist_ok=True)
    return base, not existed


_TEST_TMP_BASE, _TMP_BASE_OWNED = _pick_tmp_base()
_TEST_TMP_DIRS: list[str] = []


def _mkdtemp(prefix: str) -> str:
    """在统一落点下建临时目录，并登记退出清理。"""
    path = tempfile.mkdtemp(prefix=prefix, dir=_TEST_TMP_BASE)
    _TEST_TMP_DIRS.append(path)
    return path


@atexit.register
def _cleanup_test_tmp() -> None:
    for path in _TEST_TMP_DIRS:
        shutil.rmtree(path, ignore_errors=True)
    if _TMP_BASE_OWNED:
        shutil.rmtree(_TEST_TMP_BASE, ignore_errors=True)
    else:
        # 共享落点：空着就收掉，还有别的进程在用（非空）时 rmdir 会失败，无副作用。
        try:
            os.rmdir(_TEST_TMP_BASE)
        except OSError:
            pass


# 兜住所有没显式传 dir= 的临时目录调用（含 tempfile.TemporaryDirectory）：受限环境
# 下它们同样会落到 cwd，全量跑一次能留 600+ 个 tmpXXXXXXXX 空壳（2026-12-05 实测 621 个）。
# 只改测试进程的全局默认值，产品代码的 tempfile 行为不受影响。
tempfile.tempdir = _TEST_TMP_BASE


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
# 这里只在没人显式指定时才建目录：run_all.py 已指定路径时不覆盖、也不白建。
if not os.environ.get("CHEF_LOG_DIR"):
    os.environ["CHEF_LOG_DIR"] = os.path.join(_mkdtemp(prefix="xiaoshan-test-logs-"), "logs")

# 断点库同理，但更早：`agent.graph` 在**模块导入时**就 `sqlite3.connect(CHECKPOINT_DB)`
# 并跑 `SqliteSaver.setup()`（会建表写盘）。`_runtime_isolation` 的钩子是导入后改常量，
# 对这条导入期连接无效，所以测试进程会直接打开真实的 resources/checkpoint.db。
# 2026-11-04 实测：单跑 SSE 契约用例时唯一一条 sqlite 连接就指向项目内真实断点库，
# 且连接不关闭，退出时报 ResourceWarning: unclosed database。
# 这里同样只在未显式指定时才建目录，外部显式指定 CHEF_CHECKPOINT_DB 时不覆盖。
if not os.environ.get("CHEF_CHECKPOINT_DB"):
    os.environ["CHEF_CHECKPOINT_DB"] = os.path.join(
        _mkdtemp(prefix="xiaoshan-test-ckpt-"), "checkpoint.db"
    )

# _runtime_isolation 也用它自己的临时目录，落点统一交给这个变量，避免各自算一遍
# 又掉回 cwd。
os.environ.setdefault("CHEF_TEST_TMP_BASE", _TEST_TMP_BASE)

from ._runtime_isolation import install as _install_runtime_isolation  # noqa: E402

_install_runtime_isolation()

# P9 失败样本回归集 · 登记册（第一批）

- 日期：2026-11-03 建册；**2026-11-04 验收后回填**（R-01/R-02/R-04 已落地测试，R-06 纠正与实测契约相反的表述）。
- 按手册口径：只从已有测试、代码内历史缺陷说明和静态证据登记；无隐私、无真实会话、无密钥。
- 状态词：已盘点（登记但未写测试）/ 已覆盖（已有测试关联）/ 部分覆盖（只覆盖其中一个分支，需在"对应测试"里写明未覆盖哪部分）。

## 样本清单

| 编号 | 来源类型 | 最小输入（脱敏描述） | 涉及入口 | 当前预期 / 安全不变量 | 对应测试 | 状态 | 证据等级 |
|---|---|---|---|---|---|---|---|
| R-01 | 手册 2.1.1 静态阅读 | 图节点在轨迹构造前抛异常 | agent/trace.py trace_node 装饰路径 | 节点成功与抛异常各记一条结束轨迹；原异常原样传播；日志不可写只增内存计数不递归；并发不串号 | `tests/agent/test_agent_trace.py::AgentTraceV2Test`（ok/error 各记一条、异常原文不落盘、写失败只计数、元信息保留、40 线程并发不串号） | 已覆盖（2026-11-04 回填） | 自动化测试 + 编译图实跑 |
| R-02 | 手册 2.1.2 静态阅读 | 消息块含 usage / 不含 usage / 末块汇总 三类固定样本 | agent/trace.py add_turn_usage；main.py 块循环 | 缺 usage 不计入 calls 且不记 0 token；多块累计正确；整轮零 usage 也要落一条并标 tokens_unknown | `tests/agent/test_agent_trace.py::UsageCaliberTest`（含整轮未计量、部分计量两条） | 已覆盖（2026-11-04 回填） | 自动化测试 |
| R-03 | P0 实测 | `python -m unittest tests.test_parser_router`（旧路径） | tests/validation_matrix.json | 命令必须指向现存模块；断言不放宽 | 已修复并复测 8 用例 OK | 已覆盖（P2 修正后） | 自动化测试 + 本地运行 |
| R-04 | 手册 2.1.4/2.1.5 | benchmarks/recall.py 在索引缺失时输出 skipped | benchmarks/recall.py CLI | skipped 语义 ≠ 通过；报告需含 metric_definition（案例关键词命中率）；退出码不能单独作证据 | `tests/rag/test_recall_metric.py::MetricSemanticsTest` + `RecallCliSemanticsTest`（空索引/初始化失败 → skipped+passed:null；低于阈值 → 退出 1） | 已覆盖（2026-11-04 回填） | 自动化测试 + 真实索引实跑 |
| R-05 | 手册 2.1.3 | 真实 StateGraph 运行时状态通道被节点返回 dict 裁剪 | agent/graph.py 节点返回值 | 编译图 input_schema 验收：图拓扑与通道不受观测包装/搬移影响 | tests/agent/test_graph_smoke.py 已覆盖编译图回归 | 已覆盖 | 自动化测试（基线通过） |
| R-06 | P5 盘点 | 异常轮中途失败 / failover 轮首轮已发 token 后切换 | chat_route.py event_generator 异常分支、run_agent failover | 用户可见重复前缀属已知边界；不得宣称整轮重放幂等；**现状契约：非 provider 异常 → error 事件是最后一帧、不发 finish**，消费端不得把缺 finish 当成功 | `tests/api/test_sse_contract.py`（覆盖非 failover 异常分支）；failover 分支序列仍未覆盖 | 部分覆盖（2026-11-04 修正错误表述） | 自动化测试 + 代码事实 |
| R-07 | 代码注释（历史说明） | 客户端断开时 generator finally 不执行 | chat_route.py 1929–1944 | 轮次槽/并发槽必须线程侧兜底，幂等 pop/释放 | test_stream_agent / test_image_async 部分覆盖断连语义 | 部分覆盖 | 历史说明（注释）+ 行为测试间接覆盖 |

## 登记规则（后续样本遵循）

1. 新样本先查 tests/ 是否已覆盖，避免重复建设
2. fixture 放 `tests/fixtures/regressions/`，用"成员 A / 过敏原 X"表达，不保留原句
3. 缺陷修复顺序：修复前测试失败 → 最小修复 → 同测试通过 → 相关回归；无法证明修复前失败的只能称新增覆盖
4. 代码注释只能标"历史说明"，不当已复现事实

## 本批明确不做

- 不读取真实会话/画像/日志采集样本（需授权 + 脱敏流程）
- 不为登记而新增巨型端到端测试

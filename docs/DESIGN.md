# 数控硬质合金刀片 ISO 槽型俗称查询改写与涂层词典换版设计文档

## 1. 项目定位与核心目标
- **应用领域**：AI/ML - 搜索与推荐（工业紧固件与切削刀具在线查询改写及策略发布引擎）
- **工程定位**：将数控车间俗称检索词清洗解析、ISO 1832 槽型物理参数归一、同义词图消环扩展、脆性涂层断续切削风险拦截、数值稳定置信校准与 SQLite WAL 词典灰度换版整合为纯标准库可独立验证的后端管线。
- **目标场景**：机加工编程员与刀具选型工程师在检索刀片槽型和涂层牌号时，消除全半角及不可见字符导致的区间错位，拦截陶瓷/金属陶瓷在断续切削下的错代推荐，并在词典换版或回滚后自动失效下游陈旧缓存。

## 2. 系统模块划分与调用入口

| 子系统模块 | 核心职责 | 对外入口 | 核心实现 | 测试套件 |
|---|---|---|---|---|
| `insert_query_lexer` | 全半角/NFKC/零宽清洗与字符及 UTF-8 字节偏移精确回溯 | `CLI rewrite` / `POST /api/query/rewrite` | `src/carbide_insert_query/insert_query_lexer/` | `tests/test_insert_query_lexer.py` |
| `chipbreaker_norm` | ISO 1832 刀片型号与俗称主偏角、后角、圆弧、槽型归一 | `POST /api/geometry/normalize` | `src/carbide_insert_query/chipbreaker_norm/` | `tests/test_chipbreaker_norm.py` |
| `grade_alias_dag` | 有向别名图 Tarjan SCC 折叠消环与长度归一化束搜索改写树 | `POST /api/query/rewrite` | `src/carbide_insert_query/grade_alias_dag/` | `tests/test_grade_alias_dag.py` |
| `coating_compat_gate` | 脆性涂层断续切削拦截与 UTC 半开窗口 `[start, end)` 冲突检出 | `POST /api/coating/check` | `src/carbide_insert_query/coating_compat_gate/` | `tests/test_coating_compat_gate.py` |
| `carbide_logit_cal` | 平移 LogSumExp/Softmax 稳定计算与 Helmholtz 自由能 OOD 拒识 | `POST /api/query/rewrite` | `src/carbide_insert_query/carbide_logit_cal/` | `tests/test_carbide_logit_cal.py` |
| `tool_edition_vault` | 涂层词典发布/灰度/回滚、乐观锁与 `config_hash` 广播失效 | `CLI edition` / `POST /api/editions/publish` | `src/carbide_insert_query/tool_edition_vault/` | `tests/test_tool_edition_vault.py` |
| `release_gate` | 发版准入 GO/NO-GO 结论、SCC 环路边隔离与在用牌号可达性、窗口冲突剔除、线上同路径离线评测与回滚召回守卫 | `CLI edition admit/publish-admission` / `POST /api/editions/admit`、`/api/editions/publish-admission`、`/api/eval/aligned`、`/api/editions/recall/verify` | `src/carbide_insert_query/release_gate/` | `tests/test_release_gate.py` |
| `insert_audit_log` | 哈希链防篡改台账、原子临时文件 JSON 导出与绑定缓存 | `GET /api/audit/receipts` / `POST /api/audit/export` | `src/carbide_insert_query/insert_audit_log/` | `tests/test_insert_audit_log.py` |
| `carbide_eval_probe` | MRR / NDCG@k 离线评测与空相关集/全负桶安全返回状态码 | `CLI eval` / `POST /api/eval/probe` | `src/carbide_insert_query/carbide_eval_probe/` | `tests/test_carbide_eval_probe.py` |

## 3. 关键边界条件与防错设计

| 边界场景 | 潜在风险 | 本项目设计策略 | 代码实现 | 验证测试 |
|---|---|---|---|---|
| 含全角、零宽字符与 Emoji 的检索词 | 字符清洗后高亮切片与原文错位或字节越界 | 逐字符建立原始字符索引与 UTF-8 字节前缀映射再投影区间 | `src/carbide_insert_query/insert_query_lexer/service.py` | `tests/test_insert_query_lexer.py::TestInsertQueryLexer::test_nfkc_emoji_zero_width_span_alignment` |
| 同义涂层词典含循环引用 | 递归改写栈溢出或路径无限膨胀 | 运行 Tarjan SCC 检测并折叠强连通环为代表元，输出有环诊断并执行受限长度归一化搜索 | `src/carbide_insert_query/grade_alias_dag/service.py` | `tests/test_grade_alias_dag.py::TestGradeAliasDag::test_tarjan_scc_collapses_cyclic_aliases` |
| 时区混用与策略边界时间点叠加 | 相邻时间窗重算或跨时区生效漂移 | 全量转换为 UTC 并按严格半开区间 `[start, end)` 判定，显式报告重叠区间冲突 | `src/carbide_insert_query/coating_compat_gate/service.py` | `tests/test_coating_compat_gate.py::TestCoatingCompatGate::test_half_open_utc_boundaries_and_overlap_detection` |
| 极端大/小 Logits 与分布外噪声词 | 直接指数溢出或对无关输入给出高置信放行 | 先减局部最大值执行 `LogSumExp`，再用温度缩放校准概率与 Helmholtz 自由能阈值拒识 | `src/carbide_insert_query/carbide_logit_cal/service.py` | `tests/test_carbide_logit_cal.py::TestCarbideLogitCal::test_extreme_logits_and_ood_free_energy_rejection` |
| 并发换版写冲突与跨模块陈旧缓存 | 过期版本覆盖现网词典或下游沿用旧改写结果 | SQLite WAL `BEGIN IMMEDIATE` 校验单调版本号，更新 `config_hash` 并广播失效下游三模块缓存 | `src/carbide_insert_query/tool_edition_vault/service.py` | `tests/test_tool_edition_vault.py::TestToolEditionVault::test_optimistic_lock_and_cross_module_invalidation` |
| 评测切片无正相关候选或全负样本 | `ideal_dcg=0` 引发除零崩溃或精度虚高 | 识别空相关集与全负桶并直接归零且返回明确状态码与计数统计 | `src/carbide_insert_query/carbide_eval_probe/service.py` | `tests/test_carbide_eval_probe.py::TestCarbideEvalProbe::test_empty_relevant_and_all_negative_bucket_safe` |
| 别名成环：整版暂缓拖累正常俗称，隔离环路又可能漏掉在用牌号 | 一刀切拒绝阻断正常俗称改写，或静默消环导致在用牌号不可达 | 发版准入在缩点 DAG 上校验每个 SCC 代表元仍可达在用牌号：可达则仅隔离 SCC 内部回边（环外出口与正常俗称边保留），不可达则 `NO_GO` 硬阻断并发版单写明召回依据 | `src/carbide_insert_query/release_gate/service.py` | `tests/test_release_gate.py::TestReleaseGateService::test_cycle_with_grade_exit_is_conditional_and_isolates_only_cycle_edges` |
| 涂层规则效期重叠 | 同一时刻两条规则给出冲突动作，线上行为不确定 | 准入阶段检测半开窗口重叠并将冲突规则确定性剔除出生效版本；非法窗口（无时区/倒置）直接 `NO_GO` | `src/carbide_insert_query/release_gate/service.py` | `tests/test_release_gate.py::TestReleaseGateService::test_overlapping_windows_are_removed_from_effective_edition` |
| 离线评测与线上改写结果不一致 | 离线分数虚高，换版风险无法提前暴露 | 对齐评测强制走线上 `process_query` 同路径同 `config_hash` 并关闭凭证缓存，输出 `pipeline_aligned` 证据 | `src/carbide_insert_query/release_gate/eval_alignment.py` | `tests/test_release_gate.py::TestPipelineReleaseAndRecall::test_aligned_offline_eval_uses_same_pipeline_and_config_hash` |
| 回滚后固定输入召回漂移 | 缓存残留或净化差异导致回滚后结果与换版前不一致 | 固定输入快照绑定 `config_hash` 冻结关键字段，回滚恢复哈希后逐字段比对，全部一致才判定召回一致 | `src/carbide_insert_query/release_gate/recall_guard.py` | `tests/test_release_gate.py::TestPipelineReleaseAndRecall::test_rollback_recall_consistency_for_fixed_inputs` |
| 仅俗称输入的刀尖圆弧半径被忽略 | 合成 ISO 代号沿用默认 08 半径与工况，匹配错误牌号 | 俗称半径（`R0.4`/`刀尖0.8`/`0.4刀尖`）与工况直接驱动 ISO 半径码与断屑槽后缀，并加 `SLANG_NOSE_RADIUS_APPLIED` 告警 | `src/carbide_insert_query/chipbreaker_norm/service.py` | `tests/test_chipbreaker_norm.py::TestChipbreakerNorm::test_slang_only_nose_radius_and_duty_drive_matching` |

## 4. 核心一致性与工程不变式
- **偏移切片守恒**：对于词法器输出的任意分词，`raw_query[char_start:char_end]` 与 `raw_query.encode("utf-8")[byte_start:byte_end].decode("utf-8")` 严格一致。
- **单调版本与缓存一致性**：`tool_edition_vault` 中每次词典发布、灰度切换或回滚均在 `BEGIN IMMEDIATE` 事务中推进版本号，生成新的 `config_hash`，并触发 `grade_alias_dag`、`coating_compat_gate`、`insert_audit_log` 清除旧 `config_hash` 对应缓存。
- **发版准入三态与净化可追溯**：准入结论仅限 `GO` / `CONDITIONAL_GO` / `NO_GO`；条件放行发布的净化载荷只含被隔离环边/冲突规则之外的数据，并单独留存候选与生效双 `config_hash` 及逐条召回依据；`NO_GO` 未经 `force` 不得激活。
- **离线/线上改写同源**：离线对齐评测的预测只能来自线上 `process_query` 输出，且全部样本落在同一 `config_hash`、无凭证缓存命中。
- **回滚召回幂等**：同一固定输入在回滚恢复原 `config_hash` 后，其改写目标、首选候选、决策状态、阻断原因与刀尖半径必须与换版前快照逐字段一致。
- **审计链防篡改与原子导出**：每条拦截与改写凭证通过 `prev_digest` 与规范载荷 SHA-256 串接成不可变审计链，JSON 导出通过临时文件 `fsync` 后 `os.replace` 原子替换落盘。
- **纯标准库模块独立性**：9 个子包间严格保持有向无环依赖，仅经 `contracts.py` 与 `service.py` 衔接，任意子包可在无 HTTP 服务环境下独立实例化与测试。

## 5. 当前范围与运行边界
- 纯 Python 3.11 标准库离线运行，无第三方运行时依赖，不连接外部网络服务或远程模型权重。
- 词典规模面向典型数千条硬质合金槽型与涂层规则，不涵盖超大规模分布式倒排分片调度或实时 CAM 刀具路径几何干涉仿真。

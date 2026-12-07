# 接口与数据契约规范 (`carbide_insert_query`)

## 1. 核心数据契约

### 1.1 词法清洗输出 (`LexedToken` / `LexerResult`)
- `raw_query: str`：原始输入文本（UTF-8）。
- `normalized_query: str`：剥离零宽控制符（`\u200b`..`\u200d`、`\ufeff`、`\u2060`、Unicode `Cf`）并经全半角及 NFKC 展开的检索串。
- `tokens: tuple[LexedToken, ...]`：每个分词包含 `text`、`normalized`、`category`、`char_start`、`char_end`、`byte_start`、`byte_end`。
- 不变量：`raw_query.encode("utf-8")[byte_start:byte_end].decode("utf-8") == raw_query[char_start:char_end]`。

### 1.2 ISO 1832 槽型物理规约 (`NormalizedInsertSpec`)
- 解析标准代号 `[Shape][Clearance][Tolerance][Clamping][Size(2)][Thickness(2)][CornerRadius(2)][-Chipbreaker]`。
- 字段：`iso_code`, `shape_angle_deg`, `approach_angle_kr_deg`, `clearance_angle_deg`, `inscribed_circle_mm`, `thickness_mm`, `nose_radius_mm`, `duty_class` (`FINISHING`/`MEDIUM`/`ROUGHING`/`HEAVY_ROUGHING`), `warnings`。

### 1.3 改写有向图与消环 (`RewriteTree`)
- Tarjan SCC 强连通分量缩点：若 SCC 节点数大于 1 或存在自环，则按最高优先级和字典序择一代表元，记录 `CycleDiagnostic(members, broken_edges)`。
- 长度归一化束搜索得分：`norm_score = sum_log_weight / (path_len ** alpha)`，默认 `alpha = 0.65`，受限于 `max_depth` 与 `beam_width`。
- 缓存键：`(normalized_term, config_hash)`。

### 1.4 脆性涂层拦截与时间窗口 (`CoatingGateDecision`)
- 脆性类别：`CERAMIC`、`CERMET`、`THICK_CVD`、`CBN`；冲击切削工况：`INTERRUPTED`、`HEAVY_INTERRUPTED`、`SLOTTING_IMPACT`。
- 生效窗口：`start_utc <= eval_time_utc < end_utc`（严格左闭右开半开区间）；所有带偏移时间戳统一换算至 UTC，缺失时区信息的原始时间戳显式报错。
- 重叠冲突：同 `(coating_class, cut_mode)` 下存在交集非空的规则窗口时，标记 `OVERLAP_CONFLICT` 并输出冲突规则对。

### 1.5 数值稳定校准与自由能拒识 (`CalibrationResult`)
- 对数求和指数：`LogSumExp(z) = m + log(sum(exp(z_i - m)))`，其中 `m = max(z)`，保证输入 `[-500, 500]` 不发生上溢/下溢，相对 `decimal.Decimal` 高精度基准绝对误差 `< 1e-6`。
- 温度缩放概率：`p_i = exp((z_i - m) / T) / sum(exp((z_j - m) / T))`，`T > 0`。
- Helmholtz 自由能：`F(z; T) = -T * LogSumExp(z / T)`。若 `F > free_energy_threshold` 或 `max(p) < min_top_probability`，置 `is_ood = True` 并拒识。

### 1.6 词典版本库与缓存广播 (`EditionState`)
- SQLite WAL + `BEGIN IMMEDIATE` 校验 `expected_version == active_version`；版本过期抛出 `StaleEditionCommitError`。
- 确定性指纹：`config_hash = sha256(canonical_json(payload))[:16]`。
- 灰度路由：对 `sha256(request_id)[:8]` 取 32 位整数除以 `0xFFFFFFFF`，小于 `canary_ratio` 则路由灰度版。
- 失效广播：版本变更同步触发 `grade_alias_dag`、`coating_compat_gate`、`insert_audit_log` 清除旧缓存并记录 `cache_invalidation_log`。

### 1.7 防篡改审计台账 (`AuditReceipt`)
- `entry_digest = sha256(prev_digest + "|" + canonical_json(receipt_body))`。
- 导出接口使用同目录临时文件写入、`flush` + `os.fsync` 后 `os.replace` 原子覆盖目标路径。

### 1.8 离线评测状态码 (`EvalReport`)
- `EVAL_OK`：常规含正相关样本切片，计算 `MRR`、`NDCG@k`、`Recall@k`。
- `EMPTY_RELEVANT_SET`：单条查询无正相关标准答案，该条 `MRR = 0.0`、`NDCG = 0.0` 且不引发除零异常。
- `EMPTY_PREDICTIONS`：模型输出为空但存在正相关文档，记零命中。
- `ALL_NEGATIVE_BUCKET`：整切片均无正相关样本，`valid_query_count == 0`，整体返回 `ALL_NEGATIVE_BUCKET` 与假阳性计数。

### 1.9 发版准入结论与召回依据 (`ReleaseAdmissionTicket`)
- 准入结论三态：`GO`（无环无冲突，原载荷原样放行）、`CONDITIONAL_GO`（隔离后使用净化载荷放行）、`NO_GO`（硬阻断，整版暂缓，`enforce_publishable` 抛 `ReleaseAdmissionError`，HTTP 映射 422）。
- 别名成环：Tarjan SCC 缩点后在**缩点 DAG** 上判定代表元可达的在用牌号（取自 `grade_profiles` 键集合）。环内成员经代表元仍可到达至少一个在用牌号 => 仅隔离 SCC 内部回边并记 `ALIAS_CYCLE_QUARANTINED`；任一成员丧失全部在用牌号出口 => `ALIAS_CYCLE_GRADE_UNREACHABLE` 硬阻断，避免隔离环路漏掉在用牌号。
- 隔离粒度：仅剔除 SCC 内部边（`broken_edges`），环外正常俗称边与通向牌号的出口边一律保留，不拖累正常俗称。
- 涂层规则效期重叠：同 `(coating_class, cut_mode)` 半开区间 `[start, end)` 相交即记 `GATE_WINDOW_OVERLAP_CONFLICT`，冲突规则按确定性规则（保留较小 `rule_id`）从生效版本剔除，冲突规则不得进入生效版本；缺失时区或 `end <= start` 记 `INVALID_GATE_WINDOW:*` 硬阻断。相邻 `[T1,T2)`、`[T2,T3)` 不算冲突。
- 召回依据 `recall_basis`：写清候选/生效双 `config_hash`、在用牌号集合、SCC 数、隔离边数、剔除规则数、每环成员与可达牌号、每对冲突规则，作为发版单召回凭证。
- 净化载荷 `effective_payload` 单独计算 `effective_config_hash`；`CONDITIONAL_GO` 默认发布净化载荷，`GO` 时候选与生效哈希相同。

### 1.10 线上同路径离线评测 (`OfflineEvalAlignmentReport`)
- 离线评测必须调用与线上完全一致的 `CarbideQueryPipeline.process_query`（同一词法清洗、SCC 改写树、涂层门控、校准与 `config_hash`），并以 `use_receipt_cache=False` 强制重算，禁止使用离线独立改写结果。
- 报告输出 `online_code_path`、`pipeline_aligned`（全部样本同一 `config_hash` 且无缓存命中）、逐样本预测与 MRR/NDCG 探针结果。

### 1.11 回滚召回一致性 (`RecallConsistencyReport`)
- 固定输入快照 `RecallSnapshot` 冻结 `canonical_targets`、`top_candidate`、`decision_status`、`blocked_reason`、`nose_radius_mm` 并绑定 `config_hash`。
- 回滚后对同一批固定输入重放，逐字段比对；仅当回滚后 `config_hash` 恢复为基线且全部比对字段一致时 `consistent = True`。
- 仅俗称输入时，明示的刀尖圆弧半径（支持 `R0.4`、`刀尖0.8`、`0.4刀尖` 三种写法）必须用于 ISO 半径码匹配，并在快照中回显 `nose_radius_mm`。

## 2. HTTP JSON API 契约
- `GET /healthz`：服务存活与当前词典 `active_version` / `config_hash`。
- `GET /routes`：路由表与方法清单。
- `POST /api/query/rewrite`：完整查询解析、槽型归一、改写树、涂层拦截、置信校准与审计落盘。
- `POST /api/geometry/normalize`：单独执行 ISO 槽型物理规约。
- `POST /api/coating/check`：单独执行脆性涂层与半开时间窗校验。
- `GET /api/editions/state`：查询当前主版本、灰度版本与失效日志。
- `POST /api/editions/admit`：只评估不发布，返回发版准入 `GO` / `CONDITIONAL_GO` / `NO_GO` 结论与召回依据。
- `POST /api/editions/publish`：乐观锁发布新词典版本（不经过准入净化，保持原始入口）。
- `POST /api/editions/publish-admission`：先准入后发布；`CONDITIONAL_GO` 默认发布净化生效载荷，`NO_GO` 返回 HTTP 422（`RELEASE_ADMISSION_BLOCKED`），`force=true` 可显式强制。
- `POST /api/editions/canary`：启停或调整灰度比例。
- `POST /api/editions/rollback`：回滚至历史版本。
- `POST /api/editions/recall/verify`：对固定输入采集召回快照或校验回滚后召回一致性。
- `GET /api/audit/receipts`：查询凭证列表与哈希链校验结果。
- `POST /api/audit/export`：原子导出 JSON 凭证包。
- `POST /api/eval/probe`：运行离线 MRR / NDCG@k 评测探针。
- `POST /api/eval/aligned`：经线上同路径 `process_query` 与同一 `config_hash` 产出预测后再评测。

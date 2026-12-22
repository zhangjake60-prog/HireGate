# HireGate STATE.md (v2.0 - Post Design Review)

## 1. 定位与优先级（不可违背）
- 定位：本地核心、可选接入飞书与外部模型的单人 AI 求职筛选与人工审批助理（独立于 knowmate）。
- 优先级：1. 真实杭州求职有效 > 2. 工程一致性与故障可恢复 > 3. 面试 18 题证据映射。
- 明确不做：主号强爬、自动投递/群发、审批等同已投递、微服务拆分、凑数型多智能体、无依据绝对化合规承诺。

## 2. 架构与部署边界（适配 Apple M1 8GB 统一内存）
- 原则：一个业务后端（FastAPI）统一控权，多薄入口，SQLite 唯一事实账本。
- 本地运行：
  - FastAPI + 后台扫描 Worker（同代码库单进程）
  - SQLite（单写者持久卷）
  - n8n（Docker 容器 `hiregate-n8n`，限制 `1g` 内存；Docker Desktop 2GB 内存 + 1GB Swap）
  - FastMCP（本地薄适配层）
- 外部/独立：
  - 飞书自建应用机器人：官方 SDK WebSocket 长连接收消息与 3 秒内卡片回调（无需公网入站；本机启动需屏蔽代理环境变量并指定 `certifi` 根证书）；云盘独立多维表格（`/base/` 非 Wiki）仅作下游同步视图。
  - Dify：放独立云端环境，仅用脱敏/合成资料做 V2 检索对照（V1 用本地结构化事实清单离线可跑）。
- 权限隔离：
  - n8n 仅提交/查询，禁持 Dify 密钥、禁独立重试付费步骤。
  - FastMCP 仅调 FastAPI（2 只读 + 1 受限申请待审，禁直连 DB / 自传 `owner_id` / 直接审批 / 外投）。

## 3. 核心数据与一致性铁律（5 对象 + UNKNOWN 状态）
1. `inbound_messages`：`(env, tenant, channel, message_id)` 唯一防重，入口渠道与原招聘来源分离。
2. `jobs`：`(owner_id, origin_source, job_key NOT NULL)` 唯一；`job_key` 依次取 `来源 ID -> 规范化链接 -> (公司+职位+地点+规范化正文)指纹`；正文残缺/仅链接标为 `pending_content`（待补正文），绝不付费。
3. `evaluations`：`(owner_id, job_id, jd_hash, profile_version, eval_config_version)` 原子认领 + 租约期限与 `attempt_no`；简历更新按需重评，晚到旧任务只记账不覆写新结果。
4. `approvals`：独立 `approval_id` 绑定 `evaluation_id` + 单调递增 `decision_round` + 非空操作者白名单（`FEISHU_ALLOWED_OPEN_IDS` 为空时默认 Fail-closed 全拒）+ `expires_at`；内容变更或重开冻结旧卡，防 `A->B->A` 旧卡复活；3 秒短事务提交决定 + 审计 + 发件箱。
5. `step_executions` & `outbox`：原子预留最坏成本；发送前落盘幂等键（飞书消息 `uuid` / 写表 `client_token`）；保存 Dify `workflow_run_id`；超时且无远端编号必须置为 `UNKNOWN`（待核对），保留预留并暂停自动重试，交人工核对。

## 4. 防幻觉与双赛道产品规则
- 事实档案 `profile_facts.json`（v1.3-20261222）与评分规则物理分离。每条履历标明 `L0`–`L5` 证据强度，严禁超级别夸大（如拿 L2 练习冒充 L4 独立生产交付）。
- 保留 JD 原句、否定词、年限与必需/优先；输出「支持 / 部分支持 / 资料未体现 / 需核实」；技术失败分数留空。
- 共用一次要求抽取，独立评估赛道 A（方案/工作流/FDE）与赛道 B（Agent/应用工程），置顶硬冲突；保留「低分 / 未解析 / 预筛排除」可复核分组；每岗最多 1 张脱敏卡片（按钮：`加入待投` / `暂不考虑`）。

## 5. 验收与停止条件
- 工程 6 组：正常匹配 / 证据不足（含 L2 冒充 L4 与规则混入） / 重复与 20 并发（含 NULL ID） / 恶意注入 / 权限与版本（空名单 + 旧卡复活 + 改表） / 限流断网（含 UNKNOWN 与审批后写表恢复）。
- 业务评测：30 条真实杭州 JD 盲标（10 调试 / 20 锁定），对比人工、V1 与 V2；通过线：锁定组 Top-5 >= 4 条有效且 0 漏杀「必须看」。
- 停止条件：任一越权、未授权外传、重复自动扣费或无依据高匹配立即停机；V2 未优于 V1 则默认用 V1。

## 6. 9 天节奏与当前进度（60h 开发 + 12h 缓冲）
- **已完成（Day 1 基础设施）**：
  - `EVIDENCE.md` 与 `profile_facts.json`（v1.0）定稿；
  - Docker Desktop + 本地轻量化 n8n（`localhost:5678`）稳态运行；
  - 飞书自建应用机器人、最小权限、云盘 `/base/` 多维表格授权与 `.env` 5 项配置全部就位，本地 WSS 长连接实测收消息成功。
- **Day 2（M2）** 已接入 FastAPI 单写、原卡审批与多维表格发件箱。V1 复用一次五维提取，按真实证据等级审计并分别计算两条赛道。EV-08、EV-09 已更新至 L2，n8n 工作流编排待 M3。
- **2026-12-20 离线校准** 10 个样本位中有 9 份正文。JD-08、JD-09 预筛拒绝，7 条使用模拟提取，JD-10 待补正文。盲标尚未填写，真实模型准确率和新版飞书线上效果待验。
- **2026-12-22 Dify Cloud RAG 对照实测**：基于脱敏语料（`text-embedding-v4`、`## ` 分块、`Top K=3`）与 `qwen4-35b-a3b` 完成 3 组×20 题消融实验（`vector_only`、`hybrid+qwen3-rerank`、`hybrid+qwen3-rerank+0.5` 阈值）。人工复核确认规则评分器初评 8 条告警全部为假阳性（跨行 Markdown 否定列表作用域与否定词漏配），修复 `scripts/score_dify_eval.py` 并补回归测试后三组均 20/20；小体量静态语料策略饱和，但 `0.5` 阈值实现了超纲题检索层前置截空且 0 误杀。`EV-10` 升级至 `L2`（`profile_facts.json` `v1.3-20261222`）。
- **2026-12-22 n8n 与 FastMCP 实测**：本地 Docker n8n 导入并手动实跑 `v2ex_public_jobs_to_hiregate.json`，向 SQLite 真实入库 4 条 V2EX 岗位并自动完成 V1 评估过滤；Codex 桌面端挂载只读 FastMCP（`stdio`）实测调通 `analyze_hangzhou_market` 与 `list_hidden_ai_titles` 读取本机账本。`EV-11` 升至 `L2`，档案更新为 `v1.3-20261222`。
- **后续计划**：
  - D3–5 [门禁 2]：n8n 接入 + L1–L5 事实库规则引擎 + 预算/UNKNOWN 恢复 + 6 组工程主验收。
  - D6–7：30 条盲标 V1 vs Dify(V2) 对照 + FastMCP 权限实测（+ 可选 Coze 2h）。
  - D8–9 [门禁 3]：全量回归、脱敏审计、演示录屏与 18 题证据映射。

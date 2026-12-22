# HireGate

面向杭州 AI 岗位的本地优先筛选与人工审批助手。粘贴一份 JD，分别查看**解决方案 / 工作流 / FDE** 和 **Agent 应用工程**两条赛道的匹配结论、证据等级与风险。飞书卡片上的「加入待投」只记录意向，简历始终由本人投递。

## 从岗位到决定

```mermaid
flowchart LR
    N["n8n · 公开岗位模板"] -->|提交| A["FastAPI · 单写者<br/>127.0.0.1:8000"]
    F["飞书 WSS · 消息和点击"] <--> W["飞书 Worker"]
    W <-->|鉴权 API · 领取与回执| A
    A <--> D[("SQLite WAL")]
    subgraph V["V1 三层匹配"]
        P["规则预筛"] --> E["一次五维抽取"] --> G["证据审计与双赛道评分"]
    end
    A --> P
    G --> A
    W --> C["审批卡 · 人工决定"]
    W --> B["Bitable · 审批与进度"]
    M["只读 FastMCP · 5 个工具"] -->|GET| A
```

| 工程约束 | 如何落实 |
| --- | --- |
| 五类账本对象 | 入站消息、岗位、评估、审批、执行与发件箱各自留痕。来源 ID、规范化链接、内容指纹依次用于岗位去重。 |
| 认领与预算 | 短事务原子认领并设置租约，先提交预算预留，再调用模型。超时保留 `UNKNOWN` 和额度，禁止盲重试。过期任务不能覆盖新结果。 |
| 有依据的评分 | L0–L5 档案与 `forbidden_claims` 约束模型表述。代码复核证据、计算分数和封顶。正文残缺不付费，技术错误进入 `NEEDS_REVIEW_TECH_ERROR`，分数为 `null`，禁止记作 0 分。 |
| 人工审批 | 白名单为空时全部拒绝。审批轮次递增，旧卡失效。3 秒回调窗口内只做本机决定、审计与入队，原卡锁定，远端写表异步执行。 |
| 增量同步 | 首次写表保存 `record_id`。后续编辑只更新最新已确认记录的进度和反馈。更新持久化独立 `client_token`，60 秒未回执转 `UNKNOWN`，同一记录等待核对。 |

## 验证进度

| 范围 | 已有证据与待办 |
| --- | --- |
| M1 / M1.1 · 已实测 | 飞书 WSS 收消息、3 秒内原卡审批、云盘 Bitable 自动补列和首次写入均已联调。 |
| M2 · 已实测 | DeepSeek V1 跑过 10 个 JD 样本位。留存的 live 报告中 6 条有分、2 条预筛排除、1 条技术复核、1 条待补正文。该轮记录 3 次模型调用，无可对照盲标，准确率为 N/A。 |
| M3 · 已实测（Dify RAG） | Dify Cloud 完成脱敏知识库（`text-embedding-v4`、`## ` 分块、`Top K=3`）与 3 组策略×20 题对照（`vector_only`、`hybrid+qwen3-rerank`、`hybrid+qwen3-rerank+0.5` 阈值，`qwen4-35b-a3b`）。初评发现规则脚本 8/8 否定复述假阳性（跨行否定列表作用域与中文否定词漏配），校准并补回归测试后三组均 20/20（0 违禁、0 越级、5/5 拒答），`0.5` 阈值在超纲题将检索上下文前置截空且无误杀。`EV-10` 升至 `L2`。 |
| M3 · 已实测（n8n & MCP） | 本地 Docker n8n 导入并手动实跑 V2EX 岗位入库模板，写入 4 条真实记录并自动触发 V1 评估过滤；Codex 桌面端挂载只读 FastMCP（`stdio`）并实测调用 `analyze_hangzhou_market` / `list_hidden_ai_titles` 读取本机账本。`EV-09`、`EV-10`、`EV-11` 均为 `L2`（日报模板、飞书增量更新实写与 Coze 对照按求职需要择机补验）。 |

## 快速开始

在项目根目录使用 Python 3.14。安装依赖后可直接跑离线演示，无需密钥。

```bash
python3.14 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
python scripts/score_dify_eval.py --demo
python scripts/release_audit.py
python -m uvicorn app.main:create_app --factory --host 127.0.0.1 --port 8000 --workers 1 --no-access-log
```

首次启动生成 `data/api.token`。另开终端用 `curl --noproxy '*' http://127.0.0.1:8000/health` 检查服务。新库模型预算默认为 0。飞书、模型和只读 MCP 配置见 [RUNBOOK](RUNBOOK.md)，两个 n8n 模板见[导入指南](workflows/README.md)。

## 离线复核

```bash
python scripts/prepare_dify_eval.py --check-leaks
python scripts/score_dify_eval.py --init-template data/vector.json
python scripts/score_dify_eval.py --init-template data/hybrid.json
# 填完两份答案后执行
python scripts/score_dify_eval.py --runs vector_only=data/vector.json hybrid_rerank=data/hybrid.json
```

仅将人工复核过的两份 `corpus_*.md` 用于云端检索，每次只发题目。事实题的回答需包含对应 `EV-xx` 和关键事实。评分器按规则标记禁止宣称、能力提级、应拒未拒、事实缺乏支持，报告与待复核题号写入 `data/dify_export/rag_ab_report.md`。`--demo` 只展示合成结果。

完整回归执行 `pytest -q`，工作流脚本测试需要 Node.js，既有匹配测试依赖本机 `day1_jds_10.md` 样本。发布前用 `python scripts/release_audit.py --include-untracked` 同时检查未忽略的新文件。原始岗位材料、实验结果、令牌和数据库留在本机。

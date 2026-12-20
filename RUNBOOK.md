# HireGate · Milestone 1

## 本机跑通第一张卡

开两个终端，先启动本机服务。看到 `Application startup complete` 后再启动飞书。两个进程都保持运行，结束时分别按 Ctrl+C。

**终端一 · FastAPI**

~~~bash
cd ~/Desktop/HireGate && .venv/bin/python -m uvicorn app.main:create_app --factory --host 127.0.0.1 --port 8000 --workers 1 --no-access-log
~~~

**终端二 · 飞书长连接**

~~~bash
cd ~/Desktop/HireGate && .venv/bin/python -m app.feishu_worker
~~~

看到「飞书长连接已建立」后，用白名单账号单聊机器人，发送下面这段纯文本。

> 杭州 AI 应用工程师。负责客户需求调研、工作流设计和上线验收。要求熟悉 Python、HTTP API，有企业项目经验优先。

- 终端二出现 `pending_approval` 和 `发卡 · SENT`。卡片仅显示岗位短编号和轮次。点「加入待投」或「暂不考虑」后会出现确认提示，同一张卡再次点击会提示已失效或已处理。
- 加入待投只记录意向。决定、审计、带 `client_token` 的写表任务同事务落库。本轮不投递、不写远端表、不调用模型，人工待审的 `score` 为 `null`。
- 相同正文不会重复发卡。再测时可以把「上线验收」换成「交付培训」。仅链接和明显残缺的正文只显示 `pending_content`，不创建评估、预留或卡片。
- 若有连接而无消息，检查机器人是否已发布、账号在可用范围内、长连接订阅了 `im.message.receive_v1`。若有消息无卡，查看终端二的发卡错误码并核对机器人[发消息权限](https://open.feishu.cn/document/uAjLw4CM/ukTMukTMukTM/reference/im-v1/message/create?lang=zh-CN)。若能收卡但点击无响应，确认「事件与回调」的回调配置也选择长连接并订阅 [`card.action.trigger`](https://open.feishu.cn/document/event-subscription-guide/callback-subscription/receive-and-handle-callbacks)。回调只访问本机服务，发卡在另一线程执行。

## 环境和权限

本机已有 `.venv` 和 `.env`。新环境可用 Python 3.14 在项目根目录执行以下命令。

~~~bash
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
test -e .env || cp .env.example .env
~~~

在 `.env` 中填写 `FEISHU_APP_ID`、`FEISHU_APP_SECRET` 和 `FEISHU_ALLOWED_OPEN_IDS`。多个 open_id 用英文逗号分隔。空名单时服务拒绝全部审批，Worker 不启动。变更配置后重启两个进程。原 `feishu_ws_test.py` 已转到同一入口，不要同时开两份。

服务只监听 `127.0.0.1`。单进程用 SQLite WAL，写操作先 `BEGIN IMMEDIATE`，事务内只做本地校验与落库。`data/hiregate.sqlite3` 是唯一业务库。服务首次启动会生成本机访问令牌 `data/api.token`，不要分享或提交。Worker 不直接打开数据库。除健康检查外，所有接口都需要本机令牌。

| 接口 | 用途 |
| --- | --- |
| `GET /health` | 检查服务与数据库可读性 |
| `POST /api/v1/jobs/submit` | 提交 `text`、可选 `message_id`、`origin_source`、`source_job_id`、`url`、`company`、`title`、`location` |
| `GET /api/v1/jobs/{job_id}` | 查内部岗位编号对应的状态、任务、审批轮次和有效期 |
| `GET /api/v1/tasks/{task_id}` | 查评估版本、认领次数、租约、是否当前结果 |
| `POST /api/v1/approvals/{approval_id}/decide` | 传 `open_id`、`decision_round` 和 `decision`（`approved` 或 `rejected`） |

~~~bash
curl --noproxy '*' -sS http://127.0.0.1:8000/health
~~~

**重复、补全与重评**

- `channel` 标记入口，`origin_source` 标记原招聘平台，未知时为 `unknown`。提交字段 `job_id` 是 `source_job_id` 的兼容别名，可为空。响应的 `job_id` 是库内编号。来源 ID 优先，其次是规范化链接，最后取公司、职位、地点与规范化正文的指纹。纯文本改写后指纹会变。要把修改或补全归入原岗位，请沿用相同招聘源和来源 ID 或链接。
- 当前用保守规则检查正文。去掉链接后至少 24 个汉字或字母数字、含职责或要求等岗位用语，且无明显截断标记。已知截断时可传 `is_complete=false`。这项检查不能判断所有语义缺失。
- 消息重放直接去重。新消息提交时读取 `profile_facts.json` 的 `profile_version`，版本变更才按需重评。卡片有效期 24 小时。用新消息传 `reopen=true` 可重开，轮次递增，旧卡永久失效。同一评估可以复用结果。
- 初始可用预算为 0，验收在临时库使用 100 个整数单位。远端结果不明时保留预留和幂等键，标记 `UNKNOWN`，先人工核对。发卡进程中断后，超过 60 秒未回执的记录由下一次扫描转为 `UNKNOWN`，不会自动重发。

## Day 1 样本

将 UTF-8 的 `day1_jds_10.md` 放在根目录。建议每条用 `## JD 01` 这样的标题分隔，标记独占一行。下面仅是格式示例。

~~~markdown
## JD 01
- 来源：示例
- 人工盲标：必须看
<<<JD正文开始>>>
原文保留空行、缩进、否定词和年限。
<<<JD正文结束>>>
### 盲标
- 原因：示例理由
~~~

~~~bash
.venv/bin/python -m app.parse_jds day1_jds_10.md > data/day1.jsonl
.venv/bin/pytest -q -s
~~~

解析器只读样本，不入库。每条输出一行 JSON。`jd_text` 原样保留两条标记行之间的内容，包括末尾换行与 CRLF。`fields` 收集行内字段，`blind_labels` 收集盲标字段，`raw_before` 和 `raw_after` 保留原始标注。标记未配对时退出报错。测试使用临时 SQLite 和合成事件，不向飞书发送消息。

## 本机排障记录

### M1 8 GB 内存与 Swap

Day 1 的调优记录将 Docker Desktop 内存设为 2 GB，Swap 设为 1 GB。Compose 给 `hiregate-n8n` 限制 `mem_limit: 1g`，清理超过 168 小时的执行记录。此次复核容器上限为 1,073,741,824 字节，Linux 可见 `SwapTotal` 为 1,048,572 kB。虚拟机当前报告的总内存约 2.54 GiB，2 GB 是历史配置记录。本轮未修改 Docker 配置。

~~~bash
docker inspect -f '{{.HostConfig.Memory}}' hiregate-n8n
docker exec hiregate-n8n cat /proc/meminfo | grep -E '^(SwapTotal|MemTotal)'
~~~

### Mac 代理拦截飞书 WSS

先前长连接超时、证书链报自签名错误。Worker 会在加载 SDK 前删除大小写代理变量，设置 `NO_PROXY=*`，将 `SSL_CERT_FILE` 和 `REQUESTS_CA_BUNDLE` 指向 `certifi.where()`。保留 TLS 校验。正常启动只需终端二命令。需要在 shell 层复现直连时，在项目根目录单独使用下面的启动方式。

~~~bash
env -u HTTP_PROXY -u HTTPS_PROXY -u ALL_PROXY -u http_proxy -u https_proxy -u all_proxy -u WS_PROXY -u WSS_PROXY -u ws_proxy -u wss_proxy NO_PROXY='*' no_proxy='*' SSL_CERT_FILE="$(.venv/bin/python -m certifi)" REQUESTS_CA_BUNDLE="$(.venv/bin/python -m certifi)" .venv/bin/python -m app.feishu_worker
~~~

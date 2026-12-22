# 在本机导入 n8n 工作流
1. 按根目录 README 启动 FastAPI，保持单进程监听 `127.0.0.1:8000`。
2. 用 Docker Desktop 启动 n8n，打开 [localhost:5678](http://localhost:5678)。
3. 分别新建工作流，选择 **Import from File**，逐个导入本目录的两份 JSON。
4. 在 n8n 本机新建 **Header Auth** 凭据，名称填 `Authorization`，值填 `Bearer ` 加 `data/api.token` 的内容。
5. 在 **Submit to HireGate** 和 **Get market** 中删除占位请求头，改选 **Generic Credential Type → Header Auth** 并绑定该凭据。
6. 保持 V2EX 和健康检查节点免认证。先手动运行日报，检查 `host.docker.internal:8000` 可达及 `summary` 输出。
7. 确认调用预算后再手动运行岗位流程。筛选同时读取标题和正文，命中后提交给 FastAPI，可能触发模型调用。
8. 无匹配时默认提交零条。临时将 `SMOKE_TEST_ONE_IF_EMPTY` 改为 `true` 会提交第一条有效帖子，试完改回 `false`。
9. 确认手动结果后才启用定时节点并发布，计划为上海时间每天 09:00。勿将令牌写进模板或提交执行数据。

# HireGate 采集助手（Chrome MV3 侧边栏扩展）

轻量级 Chrome 侧边栏扩展：仅在用户主动点击时，读取当前招聘页面上**已可见**的岗位字段与 JD 正文，对链接进行追踪/鉴权参数脱敏后，通过 Chrome Native Messaging（`com.hiregate.bridge`）发送至本地 HireGate 桥接脚本。

- 不自动打招呼、不自动投递、不自动翻页或后台抓取。
- 不读取 Cookie、请求头或登录态凭据，扩展内不保存任何密钥。

---

## 3 分钟安装与启用

### 1. 在 Chrome 中加载已解压的扩展

1. 打开 Chrome 浏览器，访问 `chrome://extensions/`。
2. 打开右上角的 **开发者模式**。
3. 点击 **加载已解压的扩展程序**，选择项目目录 `~/Desktop/HireGate/extension`。
4. 加载完成后，复制扩展卡片上的 **ID**（32 位字母串，记为 `<CHROME_EXTENSION_ID>`）。

### 2. 注册 Chrome Native Messaging 桥接

在项目根目录 `~/Desktop/HireGate` 下执行安装脚本，将你的扩展 ID 写入本地 Native Messaging Host 清单：

```bash
cd ~/Desktop/HireGate
./scripts/install_chrome_bridge.sh <CHROME_EXTENSION_ID>
```

> 若后续重新加载或更换了扩展 ID，只需用新的 ID 重新执行一次上述命令即可。

### 3. 配置 `.env` 投递模式

本地桥接脚本读取根目录 `.env` 中的 `BRIDGE_TARGET_MODE` 决定写入目标：

- **`BRIDGE_TARGET_MODE=feishu_inbox`（默认）**：直接将采集到的岗位信息写入飞书多维表格收件箱，并返回 `record_id`。
- **`BRIDGE_TARGET_MODE=local_api`**：转发至本地 HireGate API 服务进行入库/后续处理。

### 4. 日常使用流程

1. 在浏览器中打开任意招聘详情页（支持 BOSS直聘、猎聘、脉脉及常规招聘网页），点击工具栏上的 **HireGate 采集助手** 图标打开侧边栏。
2. 点击侧边栏右上角 **读取当前页**，等待提取岗位名称、公司、城市、薪资、脱敏链接与 JD 正文。
3. 对照顶部 3 个完整度徽章（`岗位名`、`公司与城市`、`JD正文≥120字`）快速核对或手动补充，选择级别（`S` / `A` / `待定`）并按需填写初筛备注。
4. 点击底部 **发送至 HireGate 收件箱**，底部状态栏会显示写入结果（成功时显示 `record_id`）。

---

## 维护站点选择器（DOM 适配）

如果某招聘网站改版导致部分字段提取为空，只需修改 [`site_selectors.js`](./site_selectors.js) 中对应平台（`boss` / `liepin` / `maimai` / `web`）的 CSS 选择器数组：

- `title` / `company` / `location` / `salary` / `text` 按数组顺序匹配第一个可见元素（`text` 会合并可见匹配块）。
- `titleStripSelectors` 用于在读取标题前剥离嵌套在标题容器内的薪资或角标元素。
- 修改完成后，在 `chrome://extensions/` 点击扩展的刷新按钮即可生效，无需任何构建步骤。

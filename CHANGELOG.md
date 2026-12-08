# 更新日志

格式参考 [Keep a Changelog](https://keepachangelog.com/zh-CN/1.1.0/)，版本号遵循语义化版本。

---

## [0.2.4] - 2026-12-08

> 🐛 修 AstrBot 4.30+ 把页面标题显示成目录名；同时修正 astrbot_version 下限。

### 🐛 修复
- **页面标题显示成 `history`**：4.30+ 的 PluginPageService 在 `metadata.yaml` 没有 `views` 声明时，
  直接用页面目录名当标题。已加 `views: [{name: history, title: 消息历史面板}]`。
- **`astrbot_version` 写的是 `>=4.13.0`，但插件根本跑不了**：用了 `api/web.py` 的
  `json_response` / `error_response` / `request` 与 `register_web_api`，这些在 4.20.0 及以前都不存在，
  导入即失败。按实测提到 `>=4.26.0`。

## [0.2.3] - 2026-12-08

> 📝 补齐 intro.md 与 menu.md：之前只有 README，插件在「插件介绍」和聚合菜单里看不到。

### ✨ 新增
- `intro.md`：为什么需要、能做什么、5 个 agent 工具、保留策略与 6 个配置项、已知限制。
- `menu.md`：说明本插件**没有聊天指令**，能力只提供给 AI（工具调用）与 WebUI 页。

## [0.2.2] - 2026-12-08

> 审计：audit-recall · 可发布（本次仅补生产验证记录，无代码改动）

> 📝 补充生产环境真实调用验证（AstrBot 4.29.3，真实群聊）。

### ✅ 生产验证（真实对话，非模拟）
agent 在一次真实请求里连续调用了四个工具，全部返回 `ok`：

| 工具 | 参数 | 结果 |
|---|---|---|
| `history_recent` | `limit=50` | ok，50 条 |
| `history_by_sender` | `days=3, limit=50, sender=道` | ok，11 条 |
| `history_search` | 关键词检索 | ok 3 条；另一次 `not_found`（确无匹配，正确拒绝） |
| `image_recall` | `msg_id=547` | **ok，`sent:true`，607×1080** —— 图片真的发进了群 |

`msg_history.*` 的 ERROR / Traceback 计数 **0**。

### 🔍 观察
- **agent 会同时使用宿主的 `get_group_message_history` 和本插件工具**，两者不冲突。
  但宿主那个返回 `id,time,role,sender,text` 表头、无有效行——它只覆盖机器人自己推送的消息；
  本插件返回 `#id [时间] 昵称: 内容`，有真实内容。这正是本插件存在的理由。
- `image_recall` 发出的是 **607×1080** 的缩略图（0.2.1 把长边从 512 提到 1080 的直接效果）；
  若仍为 512，同一张图只有 288×512，群里文字基本不可读。

### 📌 宿主行为备忘（非缺陷）
- 宿主的 `register_llm_tool` **不生成 `required` 字段**（`star_handler.py:662-671` 只写 type/name/description），
  所以所有工具的 `required` 都是 `None`。各工具已对空参数返回 `invalid_argument`，实测有效。

## [0.2.1] - 2026-12-08

> 审计：audit-recall · 可发布（0 严重；3 项一般已全部修完，5 条变异回退即红）

### 🐛 修复（审计 audit-recall 的一般项）
- **重复发送**：同一回合里重复调用 `image_recall` 会重复发图，并占用 QQ 官方同一 `msg_id` 的被动回复配额。
  现在按事件级 `set_extra` 做幂等：第二次起返回 `sent:false, duplicate:true`；换一轮请求仍可再发。
- **缩略图偏小**：长边 512 下，1170×2532 的手机长截图会被缩到 237px 宽，正文小字读不出来。
  改为 1080（实测 512→2472B / 1080→4862B，多 2.4KB 换来可读性）。
- **测试抓不住"发的是图还是文字"**：把 `Image` 换成 `Plain` 时 52 例全绿。已断言组件类型为 `Image` 且 `file` 以 `file://` 开头。

### ✅ 审计确认的关键结论
- `event.send` **不经过** `result_decorate`，因此纯图片链不会被插入 `At`/`Reply`，旧 bug（`<qqbot-at-user>` 变成字面量）不会复发。
- "只回路径让宿主发图"在本机不可行：`_can_send_local_file` 只允许 workspace/temp，`plugin_data` 不在白名单，且 `computer_use_runtime=none`。现设计（插件自己发）是唯一可行路径。

### ✅ 测试
- 53 例（+1 幂等）。变异 5 条全红：不真发图、发送异常不上报、字符串 false 当 true、去掉幂等、缩略图退回 512。
- 真机一致性：线上 `main.py` / `image_proc.py` 与仓库 md5 逐字节一致。

### 📌 已知限制
- 发的是缩略图（长边 1080），不是原图。
- 与 QQ 官方**流式回复**同时开启时，`send_buffer` 为实例级，工具内 `event.send` 可能顶掉流式分片，需实测。

## [0.2.0] - 2026-12-08

> 🔧 `image_recall` 现在会把图片**直接发出去**，而不只是回一个路径。

### ⚙️ 变更
- `image_recall` 默认 `send=true`：找到缩略图后直接 `event.send` 发到当前会话，agent 不用再自己想办法发图。
- 传 `send=false` 时仍只返回路径与尺寸，供核对用。
- 发送失败如实回报 `send_failed`（含原因与路径），不假装成功。
- 模型常把布尔写成字符串：`send="false"` / `"0"` / `"no"` / 空串都按 false 处理。

### ✅ 测试
- 52 例（+2）：发送失败上报、字符串布尔解析；`test_image_recall_and_similar` 同时覆盖"直接发"与"只取路径"。
- 变异检验（3 条全红）：不真发图、发送异常不上报、字符串 false 当 true。

### 📌 已知限制
- 发的是**缩略图**（长边 512），不是原图——原图按设计不保存。要原图需改配置另存。

## [0.1.0] - 2026-12-08

> ✨ 首个版本：入站消息落库 + 5 个 agent 查询工具 + WebUI 管理页。

### 🚀 线上部署验证（AstrBot 4.29.3，真实宿主）
- 加载成功：`Loading plugin msg_history ...` → `Plugin msg_history (0.1.0)`，无 Traceback。
- 5 个工具全部注册：`history_recent` / `history_search` / `history_by_sender` / `image_recall` / `image_find_similar`。
- 宿主识别 `_conf_schema.json` 并生成 `msg_history_config.json`（6 个键与实际默认值一致）。
- 端到端：文本落库、图片生成 512x384 缩略图并落盘、真 `astrbot` 组件类同样被识别。
- 真实群消息已验证入库（`platform=爱莉希雅 / GroupMessage`）。

### ✨ 新增
- **入站落库**：文本、图片、语音都记；图片在**收到当下**取字节（官方通道给的是会过期的 CDN 链接，事后再取不可能）。
- **图片分层存储**：长边 512 的 WebP 缩略图（约 30KB）+ sha256 精确去重 + pHash 相似去重；原图默认不存。
- **5 个 LLM 工具**：`history_recent` / `history_search` / `history_by_sender` / `image_recall` / `image_find_similar`。
- **会话隔离**：会话由事件推导而非模型传入，跨会话读取一律拒绝。
- **WebUI 页**：会话查询、关键词搜索、占用统计、孤儿与过期清理。

### ⚠️ 已知限制
- 安装前的历史无法回溯（旧图片链接已失效）；超限或取图失败会留"不可回溯"记录。
- 语音转写依赖宿主 STT；未配置时只记占位。
- 视频与文件只记元信息。

### ✅ 测试
- **44 例**：存储 11 / 图片处理 7 / 主体 10 / Web 与页面 6 / 保留策略 4 / 审计回归 6。
- 变异检验（8 条，全部变红）：会话隔离、图片不落资产、webchat 跳过、sys.path 注入、
  pHash 双端还原、会话维度过滤、prune 的 fetchall、stats 受锁。

### 🐛 独立审计抓到的缺陷（audit-hist，两轮）
首轮判「需先修」7 项，复核后再补 2 项，全部已修：
- **S1 插件加载即崩**：裸 `import image_proc`，而宿主按 `data.plugins.<dir>.main` 包路径导入、
  插件目录不在 `sys.path`。已加 `_PLUGIN_ROOT` 注入 + `__init__.py`。
- **S2 pHash 符号混算**：64bit 无符号值与折叠后的负数直接 XOR，20 组同图只命中 3 组、自身距离算成 1。
- **S3 跨会话泄漏**：`image_find_similar` 扫全表 asset，A 群能拿到 B 群缩略图路径；已加会话维度过滤。
- **S4 保留策略零调度**：方法写了但无调用点，180 天/512MB 承诺落空；已接 `initialize` 定时任务。
- **S5 缩略图永不删**：`prune_orphan_assets` 只删 DB 行；且 `execute` 缺 `fetchall`，游标在后续 DELETE 时复位导致路径列表为空。
- **S6 清理循环绕锁 + 只删文本**：并发下 `cannot commit`，且删 200 条文本后 `asset_bytes` 零变化仍 break。
- **S7 配置恒为默认**：缺 `_conf_schema.json`，宿主不传 config，6 个键全部回落默认值。
- **G3 读路径无锁**：`stats/count/get/asset_of` 裸用共享连接，并发读写实测 `InterfaceError`。

### 📌 测试盲区（这次最该记的一条）
首轮的两个严重缺陷都是**测试夹具自己掩盖**的：
- `conftest.py` 把插件目录塞进 `sys.path`，于是「真实部署能否导入」永远测不到；
- pHash 用例只用 16bit 小整数，永远碰不到 64bit 符号折叠。
已补反向用例：子进程剔除 sys.path 后加载、`(1<<63)` 边界值往返。


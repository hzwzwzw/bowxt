# 数据库接收后端

`BOWXT_SYNC_MODE=database` 为默认值，固定每 15 秒开始一轮读取。与发送线程独立；
`paused` 同时暂停接收和发送。`polling`、`unread` 为可选的旧 UI 接收方式。

## 数据流与 API

微信仍须运行并登录。接收线程只读取账号目录中的文件，不连接 AT-SPI、不打开会话、
不读取进程内存。读取流程为：稳定文件快照 → 页面 HMAC → WAL 校验与提交恢复 →
SQLite quick_check → 原生消息/发送者映射 → 既有 SQLiteStore/SSE/Agent 消费接口。

WebIM 和 Agent HTTP/Python API 保持兼容。消息 ID 为 `db:<原生会话ID>:<server_id>`，
缺少 server_id 时使用 local_id；图片补齐更新同一消息。`raw` 保留原生会话、消息类型、
发送人来源及资源路径。普通微信和企业微信通过独立的 domain/organization 路由。
框架发送的 UI 回显保留原队列消息 seq；`database_message_links` 持久关联它与原生 ID，
避免 UI 确认更新可见 ID 后又产生第二个气泡。同文同时间的不同原生入站 ID 保持独立。

`timestamp` 来自数据库真实发送时间；`received_at` 仍为 Bowxt 首次接收时间。
首次读取会话只建立基线，避免 Agent 重答旧消息。游标持久化在 Bowxt 数据库旁的
`database-cursors.json`；消息保存成功后才提交游标。账号目录改变必须重新初始化。

直接诊断（不推进生产游标，不写消息，不触碰 UI）：

```python
from bowxt.database import DatabaseReader
from bowxt.store import SQLiteStore

store = SQLiteStore('/home/wechat/.local/share/bowxt/messages.db')
reader = DatabaseReader(
    '/home/wechat/.local/share/bowxt/database-keys.json',
    '/tmp/bowxt-diagnostic-cursor.json',
)
messages = reader.poll(store.list_chats(enabled_only=True), history_limit=10)
for message in messages:
    print(message.chat, message.sender, message.timestamp, message.type.value)
```

发送仍使用唯一 UI 工作线程的 `WeChatClient.send_text`，保留窗口、草稿、坐标、弹层验证、
限流和可见回显确认。数据库模块不包含发送函数，不写入微信库，也不访问 CDN 或微信协议。

## 密钥与资源

管理员通过单独授权的初始化流程取得并验证数据库密钥及图片密钥，保存在权限 0600 的
`BOWXT_DATABASE_KEYS` JSON 文件中，格式与导入步骤见 [README](README.md#数据库模式配置)。
运行 `./manage.sh database-config PRIVATE_JSON`，配置通过标准输入进入容器，经只读快照校验
后原子安装；已有配置需显式 `--replace`，再重启 Web 加载。仓库仅提供占位模板和配置导入器，
不包含密钥提取工具或真实密钥。正常服务不提取密钥；账号切换、
密钥轮换或微信版本改变时需要管理员重新验证。严禁把真实密钥、数据库、图片或日志提交 Git。

图片以消息 packed_info 和 XML 中的资源摘要匹配，优先 `_h.dat` / `.dat`，排除 `_t.dat`。
Linux V2 覆盖 AES 解密、PKCS7、XOR 尾部及 wxgf/HEVC 转 PNG；解码器只接受管道输入，
不允许网络协议。来源记为 `database_original`，kjfwd-bot 将它视为清晰图片。
资源未下载或暂不能解码时保留 `raw.image_error` 并重试补齐，不会悄悄切回 UI 截图。
文本、系统、引用/XML、文件、语音、视频等消息保留分类与内容；当前附件像素提取适配图片，
不承诺语音转写或视频完整导出。

## 2026-12-02 实机验证

目标：Linux 微信 4.1.1.8，ELF SHA256
`1630e2bf9ad852e4fca938bb83f99c40d5d8acecdd09b6aa4aac53df761377cf`。

- 已验证数据库页面认证、已提交 WAL 恢复与多类数据库的 quick_check。
- 已读到两个普通联系人、多群及企业部门群的真实记录；24 条历史抽样读取约 0.8 秒。
- 测试图片从 `.dat` 直接解码为 864×1536，与微信全尺寸缓存的采样像素平均误差
  约 0.61/255，且人工核对画面一致；另测 8 个新旧资源全部解码。
- 特别防止假成功：HEVC 可能对错误的尾部返回同尺寸受损图片；初始化验证同时检查填充、
  严格解码和参考像素，不能仅凭文件头/尺寸认定密钥正确。
- 本地与隔离容器最终各通过 165 项测试；真实键鼠发送测试已确认，并验证数据库出站记录
  与发送队列回显只保留一条。连续数据库周期约 15 秒，稳定单轮约 0.3–0.5 秒。

Ghidra 全程序分析遇到启动/客户端时限，未据此宣称完成全程序反编译；最终相关指令由
离线 objdump 观察与真实页面/图片验证交叉确认。完整证据包保存在任务私有临时目录，
不加入仓库，避免携带目标数据和完整运行环境信息。

## 普通微信群中的企业微信成员组织

对于发送人原生 ID 以 `@openim` 结尾的联系人，解析 `contact.extra_buffer` 的 protobuf
字段 1（app_id）、字段 2（wording_id），精确关联 `openim_wording`，将组织名称放入
既有 `sender_organization` 字段，供 WebIM 和 Agent 使用。`raw.sender_organization_source`
标记为 `openim_wording`；这是发送人的组织，不改变会话本身的 domain 或 organization。
无需让机器人改用企业微信身份加入群聊。

匹配以原生发送人 ID 为准，不按昵称、备注或简介推断组织。缺失、损坏、未知或存在冲突的
组织映射返回空值，避免误授予组织成员权限；企业部门会话的既有读取路径保持不变。
该补充对后续读取的消息生效，不主动重放或改写已经入库的消息。

2026-12-02 已用普通微信群中的企业微信成员消息验证组织映射，确认会话仍为普通微信；
另对企业部门会话做发送人与组织回归检查。自动化测试包含畸形 protobuf、同名联系人、
组织映射歧义与普通/企业群接收路径。不发布真实联系人目录、原生消息 ID 或生产验证数据。

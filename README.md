# 飞书文档更新工具

这个工作区已经放好一个本地小工具，用来通过飞书开放平台更新云文档。

## 你需要准备

1. 在飞书开放平台创建一个「企业自建应用」。
2. 给应用开通云文档相关权限，至少需要可读、可写文档内容的权限。
   - 如果使用 `https://xxx.feishu.cn/wiki/...` 这种 Wiki 链接，还需要开通 Wiki 节点读取权限，例如 `wiki:node:read` 或 `wiki:wiki:readonly`。
3. 把应用添加到目标文档的协作者里，或确保应用有权限访问文档所在空间。
4. 复制 `.env.example` 为 `.env`，填入 `FEISHU_APP_ID` 和 `FEISHU_APP_SECRET`。

## 常用命令

验证凭证：

```bash
./feishu-doc auth-test
```

查看文档块：

```bash
./feishu-doc blocks --doc "https://xxx.feishu.cn/docx/xxxxxxxx"
```

也可以直接传 Wiki 链接：

```bash
./feishu-doc blocks --doc "https://xxx.feishu.cn/wiki/xxxxxxxx"
```

把 Markdown 内容追加到文档末尾：

```bash
./feishu-doc append --doc "https://xxx.feishu.cn/docx/xxxxxxxx" --from notes.md
```

替换整篇文档正文：

```bash
./feishu-doc replace --doc "https://xxx.feishu.cn/docx/xxxxxxxx" --from notes.md --yes
```

`./feishu-doc` 默认使用 Codex 自带的 Python 运行时，避免本机没有安装 macOS Command Line Tools 时无法运行 `python3`。

## 多维表格

使用多维表格前，需要开通多维表格相关权限。读取字段至少需要 `bitable:app:readonly`、`bitable:app` 或 `base:field:read`；新增记录建议开通 `bitable:app`。

查看一个多维表格里的数据表：

```bash
./feishu-doc bitable-tables --url "https://xxx.feishu.cn/wiki/xxxxxxxx?table=tblxxxx&view=vewxxxx"
```

查看字段结构：

```bash
./feishu-doc bitable-fields --url "https://xxx.feishu.cn/wiki/xxxxxxxx?table=tblxxxx&view=vewxxxx"
```

新增一条记录：

```bash
./feishu-doc bitable-add --url "https://xxx.feishu.cn/wiki/xxxxxxxx?table=tblxxxx&view=vewxxxx" --fields-json record.json
```

## 支持的 Markdown

当前内置了常用内容转换：普通段落、`#` 到 `######` 标题、无序列表、有序列表、引用和代码块。复杂的表格、图片、多维表格等内容建议后续按你的实际文档模板再扩展。

## 在飞书里控制 Codex

这个项目也提供了一个本地桥接服务：飞书机器人收到 `/codex ...` 消息后，把任务交给本机 Codex CLI 执行，再把结果回复到飞书。

### 启动

```bash
./feishu-codex
```

默认监听：

```text
http://127.0.0.1:8787
```

飞书事件订阅要求公网 HTTPS 地址。开发测试时可以用 ngrok 或 cloudflared 把本地端口暴露出去，然后在飞书开放平台的「事件订阅」里配置回调 URL。

### 飞书开放平台需要配置

1. 创建或使用已有的企业自建应用。
2. 打开机器人能力，并把机器人拉进目标群。
3. 在「事件订阅」里订阅接收消息事件，例如 `im.message.receive_v1`。
4. 把 `.env.example` 复制为 `.env`，补齐：
   - `FEISHU_APP_ID`
   - `FEISHU_APP_SECRET`
   - `FEISHU_VERIFICATION_TOKEN`
   - `FEISHU_CODEX_ALLOWED_OPEN_IDS`
5. 给应用开通发送/回复消息相关权限，并发布或安装到企业。

### 怎么在飞书里用

在群里或私聊机器人发送：

```text
/codex help
/codex 帮我看看这个项目现在是什么状态
/codex 跑一下测试并总结结果
/codex 修复 README 里的错别字
```

安全规则：

- 只读类任务会直接用只读模式执行。
- 看起来会修改文件、安装依赖、提交、部署的任务，会先返回确认码。
- 回复 `确认 1234abcd` 后，才会用可写模式执行。

如果还没填 `FEISHU_CODEX_ALLOWED_OPEN_IDS`，服务会拒绝所有飞书用户，避免机器人被误用。

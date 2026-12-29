[![MagpieX — Bring your AI to where you communicate. 在微信里把文件交给 Codex，结果回到同一条私聊。示例报价单按整箱计算](assets/showcase-zh.png)](assets/walkthrough.mp4)

[![Apache 2.0](https://img.shields.io/badge/license-Apache--2.0-0c433b)](LICENSE)
[![版本 v0.4.0](https://img.shields.io/badge/version-v0.4.0-b57b23)](https://github.com/xiaolang0729-a11y/MagpieX/tree/v0.4.0)
[![Gateway checks](https://github.com/xiaolang0729-a11y/MagpieX/actions/workflows/checks.yml/badge.svg?branch=main)](https://github.com/xiaolang0729-a11y/MagpieX/actions/workflows/checks.yml)

**MagpieX 是一款可自行部署的微信与 Codex 连接器。** 把微信里收到的照片、视频或文档转给助手，直接在私聊里提问、收结果。想接着问，助手会沿用同一条 Codex 云端会话。整个过程都不用切换应用。

[English](README.md) · [使用示例](#微信里收到一份报价单) · [快速上手](#快速上手) · [隐私与确认](#隐私与确认) · [开发者指南](#开发者指南)

[30 秒演示](assets/walkthrough.mp4) · [安装指南](PRODUCTION.md) · [验收记录](VALIDATION.md)

想先看看使用效果？[下载源码包](https://github.com/xiaolang0729-a11y/MagpieX/archive/refs/tags/v0.4.0.zip)并解压，双击打开 [examples/tour.html](examples/tour.html)。可切换中英文和三种示例，无需 Docker 或账号。录屏前半段是预设对话，后半段是本机网关实际返回的模拟回执。没有使用真实微信聊天记录。

<details>
<summary>看看照片对比与视频分析示例</summary>

![示例对话，比较两张商品标签照片](assets/photo-zh.png)
![示例对话，结合画面与语音提取修改意见](assets/video-zh.png)

视频例子需要配对工作区并具备音视频工具。基础模式只提供无声画面预览。

</details>

## 微信里收到一份报价单

供应商发来一份 PDF。你需要 100 本笔记本，单价 5 美元。准备 500 美元就够了吗？

把这份[虚构报价单](./examples/sample-quote.pdf)作为单个 PDF 转给微信助手，收到附件登记回执后再提问。

> **你** · 我需要 100 本，最少要订几箱？多少钱？
>
> **MagpieX** · 供应商只卖整箱，每箱 48 本。最少要订 **3 箱，共 144 本**。货款 **720 美元，运费另计**，比你需要的多 44 本。
>
> **你** · 帮我拟一句话，问问能不能只订 100 本。
>
> **MagpieX** · 请问最后一箱可以拆零吗？我一共需要 100 本，麻烦按这个数量报价，运费请单列。

草稿会回到你的微信。要发给供应商的内容，由你决定。

## 可以发什么

连通后，直接在私聊中用日常语言提问。自然语言模式下可省略 `/codex` 前缀。

| 发给助手 | 可以这样问 |
| --- | --- |
| 两张照片，支持静态 HEIC/HEIF | “哪一张更能看清缝线？” |
| PDF、DOC、DOCX 或 TXT | “哪些交付日期已经确认，哪些只是预估？” |
| XLS、XLSX 或 CSV | “哪些项目超出了预算？” |
| PPT 或 PPTX | “这份演示文稿需要我们做哪些决定？” |
| MP4 或 MOV 短视频 | “从预览画面里能看清标签上的哪些字？” |

每组最多 **3 个单独发送的附件**，请在最后一件发出后 **5 分钟内**提问。回执按顺序列出已登记的附件类型，网关会在提问后下载。发 `进度` 或 `/status` 查看状态，发 `取消附件` 或 `/cancel` 放弃待提问的附件。普通回复附带耗时，全文上限为 1,500 个字符。

- **文件大小**　单份文档和含文档的整组附件上限均为 100 MiB。图片和音视频单件最多 10 MiB。不含文档时，整组最多 20 MiB。
- **预览范围**　静态 HEIC/HEIF 照片最多 2450 万像素。PDF 和幻灯片最多检查前 32 页，幻灯片只提取文字。表格公式仅读取已保存的结果，缓存可能过期。基础视频预览采用无声抽帧。

### 如果文件没收到

微信有时只发来文件卡片。可以长按文件，选「引用」并用文字提问，这次只处理引用的文件。如果微信仍只提供文件名和大小，网关就无法取回原件。补传功能仅在已配对的直接处理模式下可用。发 `补传文件`，在自己的 HTTPS 网关页面输入一次性补传码，上传一份文档后回到私聊提问。请勿分享补传码。

如果回执显示缺件，先核对当前清单。可以补发缺件，也可以发 `仅处理已收 分别总结`，只处理清单中的附件。保留中间的空格，把「分别总结」换成自己的问题。补发后也需核对清单并确认，或单独发 `继续处理` 再提问。

### 配对工作区后

要结合画面和声音分析原片，需另行配对 Codex 工作区，并具备相应媒体工具。视频和 MP3、M4A、WAV 音频最长 60 秒。配对后开启直接处理模式，还能用语音提问、设置提醒和定时简报，发送 `定时帮助` 查看用法，定时按北京时间执行。

**每次任务可回传一张新图或一份新文件。** 例如「把刚才的幻灯片整理成一页 PDF」或「创作一段 10 秒的原创音乐，发我 MP3」。具体能制作哪些文件取决于会话可用的工具。音视频文件每份最多 **20 MiB**，文档、文本、数据和转换后的图片每份最多 **8 MiB**。查看[全部 25 种文件扩展名](PRODUCTION.md#文件回传格式)和[配对升级步骤](PRODUCTION.md#工作区配对与恢复)。

**配对关系绑定指定的网关地址和云端会话。** 新安装的服务可以先做只读问答和附件预览。要使用以上能力，需按照[配对指南](PRODUCTION.md#工作区配对与恢复) 配置自己的 HTTPS 地址并完成配对。语音、文件回传和提醒功能请用自己的手机逐项验证。

**可选的开发任务。** 启用[本人同权模式](PRODUCTION.md#本人同权模式)后，试着发「运行项目测试，修复失败的用例」。原会话的用户消息只显示 `【微信】` 和你的请求，附图照常显示。工作区另行领取文档提取内容和文件回传说明。此模式默认关闭。

## 快速上手

### 先试一下，不用账号

下载并解压项目，打开项目目录里的终端。启动 Docker，确认已安装 Compose v2，运行这一条命令。

```sh
docker compose -f compose.demo.yaml up --build
```

打开 [本机演示页](http://127.0.0.1:3001/)，在「路由模拟」点「模拟发送」。预填的 `/codex hello` 会返回模拟回执。按 Ctrl+C 结束演示。

<details>
<summary>看看手机上的演示界面</summary>

<img src="./assets/demo.png" width="320" alt="MagpieX 本地路由模拟和 hello 回执">

</details>

演示只模拟消息分发，无需账号、密钥或配置文件。要试上面的报价单，请继续连接你自己的微信和 Codex。

### 连接真实微信

你需要微信的 **ClawBot** 入口，以及**一条有权通过 CLI 访问的 Codex 云端会话**。请私下保管完整的会话 UUID。下列部署方式任选一种。

| 部署方式 | 第一步 |
| --- | --- |
| 自己的 Linux amd64 主机 | 准备 Python 3.12、Docker 和 Compose v2.20 以上，运行 `python3 start.py connect`，按提示输入会话 UUID。 |
| Render 云端 | 在自己的仓库用 [render.yaml](render.yaml) 创建 Blueprint。部署前核对服务与持久磁盘费用。 |

**云端部署**　按钮打开 Render 预览，确认前请检查费用。模板使用付费常驻实例和 1 GB 持久盘，关闭自动部署。私有仓库需先授予 Render 读取权限。用自己的分支时，请从 Render 的 Blueprint 入口选择自己的仓库。

[![Deploy to Render](https://render.com/images/deploy-to-render-button.svg)](https://render.com/deploy?repo=https://github.com/xiaolang0729-a11y/MagpieX)

**本机部署**　可先运行 `python3 start.py doctor` 只读检查。若默认端口已占用，首次安装可用 `python3 start.py connect --port 3100`。后续重启会沿用端口。完整会话编号可在目标工作区的私有终端查看 `CODEX_THREAD_ID`，请勿发到聊天里。

**在接入向导里完成三步**

1. 打开[本机管理页](http://127.0.0.1:3000/)或自己的 Render HTTPS 地址。用私有 `.env` 或 Render 环境中的 `ADMIN_KEY` 登录，核对会话指纹。
2. 先授权 Codex，再扫描管理页上的微信二维码。一个微信绑定只能有一个监听实例。
3. 在微信助手私聊发送 `只回复 5831`。检查原 Codex 会话和手机回信，再试上面的报价单。

点击「复制测试指令」后，页面会自动检查新回信，最长两分钟。微信接口受理后，请在手机和原会话核对数字。

<details>
<summary>查看手机上的接入向导（模拟状态）</summary>

<img src="assets/connect.png" width="340" alt="连接 Codex、扫码绑定、测试收发三个步骤">

</details>

主机要保持在线。请私下备份数据卷和密钥。使用 `python3 start.py connect --stop` 停止本机服务并保留数据。详细步骤见[部署和恢复手册](PRODUCTION.md)。

## 隐私与确认

MagpieX 为独立项目。微信和 Codex 的可用性取决于账户、所在地区及上游服务。

- **仅限绑定者本人的私聊。** 请逐个转发想处理的内容。网关跳过群聊和他人消息。支持引用单份文档或以文件方式发送的照片，不支持合并转发聊天记录。
- **了解资料会去哪里。** 网关加密保存微信凭据、排队内容等部分字段。主机保留 Codex 登录状态。提交的材料会传给 Codex 和本次实际使用的工具，发送前请先脱敏。
- **保留工具自身的审批。** 默认要求修改前回原会话确认。开启本人同权后，符合条件的新私聊可请求修改代码、推送 GitHub 和部署，沿用原会话的权限和审批规则。任何能控制该微信账号的人都可能发出此类指令。网关无法强制拦截每一次云端工具调用。微信的编号确认仅适用于定时和队列管理。

## 开发者指南

网关通过微信 iLink 接收私聊消息，准备附件，按顺序把任务交给同一条会话。Codex CLI 每次续接一轮，结果经 iLink 返回原私聊。可以使用哪些技能和插件，取决于会话已有权限。

```mermaid
flowchart LR
  W["本人微信私聊"] <-->|iLink| G["自托管 MagpieX"]
  G <-->|Codex CLI| C["指定云端会话"]
  G <-->|持久存储| S[("SQLite")]
  G <-->|可选配对 · HTTPS| A["多媒体工作区"]
```

| 功能 | 代码入口 |
| --- | --- |
| 消息接收与路由 | `gateway/ilink.py`、`gateway/protocol.py` |
| 附件处理 | `gateway/attachments.py`、`gateway/file_references.py`、`gateway/documents.py` |
| 会话与队列 | `gateway/cloud_cli.py`、`gateway/cloud_queue.py` |
| 文件类型与校验 | `gateway/result_formats.py`、`gateway/office_worker.py` |
| 进度与回传 | `gateway/feedback.py`、`gateway/weixin_upload.py` |

在仓库根目录使用 Python 3.12 运行测试。测试使用模拟连接。

```sh
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements-dev.txt
.venv/bin/python -m pytest -q
```

需要特殊接入方式时，可参考[人工审核模式](CLOUD.md)和 [MCP 事件订阅](MCP.md)。普通接入无需这两项。

## 路线图

当前已接入 **微信 ↔ Codex**。优先简化这条链路的部署和故障恢复。长期希望支持更多通信平台和 AI Agent。

## 参与贡献

欢迎改进新手指引、补充媒体样本和连接中断测试。请先阅读[贡献指南](CONTRIBUTING.md)。涉及安全问题请遵循[安全报告说明](SECURITY.md)。

## 许可证

MagpieX 采用 [Apache License 2.0](LICENSE)（SPDX 标识为 `Apache-2.0`）。第三方材料沿用各自的许可证，详见[第三方声明](THIRD_PARTY_NOTICES.md)。

# AI+跨境电商 OPC 内容量化增长引擎

深圳科赛力量有限公司的跨境电商短视频内容生产系统。项目包含 8888 集合控制台和 8 个独立业务服务；视频下载与脚本解析统一由 9992 负责，脚本产出与适配分别统一为 9993、9994 的纯 AI / AI＋实拍混剪两条线路，片段合成、Seedance 与 MiniMax 均并入 9995。

## 唯一运行方式：Docker Compose

本项目只支持 Docker，不再提供 macOS LaunchAgent、Windows 计划任务、本机 Python 虚拟环境或 Service-Runtime 启动方式。所有容器均使用 `restart: unless-stopped`，Docker Desktop 启动后会自动恢复。

8888 负责显示状态、全局配置、程序更新和打开各 Agent。Agent 的启动、停止和自动恢复全部由 Docker Compose 管理，所以卡片中只有“打开”按钮。

### 首次配置

1. 安装 Docker Desktop，并启用“登录时启动 Docker Desktop”。
2. 直接运行对应系统的启动脚本。首次启动会自动选择代码仓库所在盘，在仓库的上一级目录创建 `.env` 中的三个存储路径。例如代码位于 `/Volumes/ExampleDisk/opc-agent-suite`，则默认为：

```dotenv
OPC_VAULT_ROOT="/Volumes/ExampleDisk/Obsidian Vault"
OPC_DOCKER_DATA_ROOT="/Volumes/ExampleDisk/OPC-Data/docker"
VIDEO_ASSEMBLY_WORK_ROOT="/Volumes/ExampleDisk/OPC-Data/Video-Assembly-hd"
```

已有 `.env` 时启动脚本不会修改或覆盖。如需使用其他存储位置，再手动修改这三个值。

- `OPC_VAULT_ROOT`：业务资料库，容器内统一映射为 `/vault`。
- `OPC_DOCKER_DATA_ROOT`：Docker 持久配置和 Agent 数据。
- `VIDEO_ASSEMBLY_WORK_ROOT`：9995 片段合成的装配记录、缓存及运行资料。

启动脚本会在已挂载且可写的上一级目录或盘符下自动创建这三个根目录，并根据 `storage-template` 补齐空白业务资料库结构和根目录 `CLAUDE.md`。重复启动只补充缺失目录和缺失模板文件，不会覆盖已有文件。外置盘未挂载时脚本会拒绝创建和启动，避免误写回电脑内置盘。

### 启动、停止和检查

macOS/Linux：

```bash
./scripts/docker_up.sh
./scripts/docker_health.sh
./scripts/docker_stop.sh
```

Windows PowerShell：

```powershell
.\scripts\docker_up.ps1
.\scripts\docker_health.ps1
.\scripts\docker_stop.ps1
```

启动后打开 [http://127.0.0.1:8888/](http://127.0.0.1:8888/)。

首次启动完成后，日常更新分为两步：先用 GitHub Desktop（或 Git）手动拉取 `main` 最新代码，再运行对应系统的 `docker_up` 脚本。脚本会迁移旧配置、使用最新代码重建 Docker，并等待全部服务恢复健康。只重启 Docker Desktop 或执行 `docker compose restart` 不会重新构建镜像。

启动脚本会扫描旧 Agent 的 API 地址、模型和 API Key，把无冲突且全局尚未配置的值迁移到 `OPC_DOCKER_DATA_ROOT/config/.env`。迁移前会在 `OPC_DOCKER_DATA_ROOT/config/ai-config-backups/` 自动备份；迁移完成后写入一次性标记，后续更新不会重复执行。若旧 Agent 配置彼此冲突，请打开 8888 的“全局 API / 模型”页面选择要保留的值。

修改全局 API 或模型后，在同一页面点击该配置组的“重启”按钮。系统只重启使用该组配置的 Agent，并等待它们恢复健康；不会删除任务、配置或业务文件。重启会清除 Agent 进程内的一次性覆盖，使其重新继承全局设置。

独立 Docker 控制服务不开放宿主机端口，只接受 8888 使用私有令牌调用，用于重启应用全局 AI 配置的对应 Agent。它需要挂载 Docker Socket，因此不要把服务端口暴露到局域网或公网。

停止和重建容器不会删除外置盘中的持久数据。不要执行 `docker compose down -v`，也不要手动删除 `OPC_DOCKER_DATA_ROOT`。

## 服务端口

| 端口 | 服务 |
|---:|---|
| 8888 | 集合控制台 |
| 9992 | 视频下载与脚本解析 |
| 9993 | 脚本产出（纯 AI / AI＋实拍混剪） |
| 9994 | 脚本适配（纯 AI / AI＋实拍混剪） |
| 9995 | 片段产出与片段合成 |
| 9996 | 成品管理 |
| 10000 | AI＋实拍混剪 |
| 10004 | 配音 |
| 10006 | 脚本创作与适配（线路 1–3，当前开放 Omni） |

Seedance 与 MiniMax 的可选原片参考统一读取 `02参考脚本分镜图/<产品>/<原视频ID>/人物参考图.png`。系统从适配稿文件名中的原视频 ID 匹配该图；勾选“本批提取原片拍摄质感”后，使用全局 AI 设置中的“视频解析模型”先提取光线、纹理、噪点等拍摄质感文字并缓存，不再把原图上传给人物生图模型。提取结果不包含原人物的脸、体型、服装或具体场景，新人物依据脚本设计，后续片段仅用新角色自己的身份图保持一致；不勾选则不分析原图。生成片段分别保存到 `05AI片段/seedance`、`05AI片段/minimax`，导出后进入对应的 `06合成工作区`。图片与视频继续使用各自独立的 API 地址、模型和密钥；付费视频任务不会自动重复提交。

两者的功能1按适配脚本中的角色 ID 分别生成独立角色图，再由程序拼成带 `character_01` 等编号的角色参考板；四个角色采用四宫格。页面只展示角色参考板，每个角色的独立原图保留在后台，用于复用、续做和拼板，不单独展示。每个新角色需要一次图片生成调用，费用可能比旧版多人合图增加；后续片段按同一角色 ID 复用身份，不会因描述相似而自动合并不同 ID。原片拍摄质感提取仍是可选项，不与新角色编号建立身份对应。故事版和视频只使用参考板识别角色，不得把编号、格线或整张参考板当成成片。已有图片保留，不会因本次升级自动付费重做；要替换旧版近似原人物的图片，可勾选“强制重跑”再执行功能1。角色单图和角色索引随参考板同步导出、恢复和删除。

原 9991 与 10001 采集服务已停止编排，纯 AI 和混剪线路都从 9992 的 URL 下载与解析入口开始。`Video-Collection` 与 `Hybrid-Video-Collection` 源码目录仍保留，需要恢复 FastMoss 自动采集时可重新接入。

9993 与 9994 均在页面中选择纯 AI 或 AI＋实拍混剪线路；混剪再选择钩子或 CTA。两条线路共用最新版的生成、裂变与适配引擎、提示词及模型支持，只按线路区分业务目录和分类。9993 保留混剪 `03复刻裂变脚本/<类型>/<产品>/<来源脚本>` 目录，9994 写入对应模型的 `04适配脚本`。原 10003、9999 不再独立编排，已有脚本和业务记录保持原位置。

10006 继续作为独立的脚本创作与适配入口，直接输出 9995 可读取的适配稿，不保存普通中间脚本。

## 数据边界

- 业务输入输出：`OPC_VAULT_ROOT`
- 容器配置和 Agent 状态：`OPC_DOCKER_DATA_ROOT`
- 9995 片段合成装配记录：`VIDEO_ASSEMBLY_WORK_ROOT`
- 产品映射库：`Finished-Video-Manager/config/product_mappings.json`，属于本机数据，不应提交到 Git。
- Docker 镜像、构建缓存和容器层仍由 Docker Desktop 管理；如需迁移它们，请在 Docker Desktop 中修改磁盘映像位置。

## 常用排查

```bash
docker compose ps
./scripts/docker_health.sh
docker compose logs --tail=200 console
docker compose logs --tail=200 video-generation
```

若外置盘盘符或挂载点变化，只修改 `.env` 中的三个宿主机路径，再重新执行启动命令。不要在 Agent 内保存旧的宿主机绝对路径。

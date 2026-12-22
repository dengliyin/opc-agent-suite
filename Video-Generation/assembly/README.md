# 片段合成智能体

片段产出智能体内置的完全离线产品视频扫描与拼接工具。

## 启动

启动 9995 后，从片段产出首页的“片段合成”入口进入，地址为 `http://127.0.0.1:9995/assembly`。

## 工作流

页面扫描以下目录：

```text
$OPC_VAULT_ROOT/wiki/视频/纯AI视频/06合成工作区
```

扫描结果分为已有成品、待拼接、已归档和异常。“待拼接”项目可以选择后拼接；“已有成品”中仍保留源素材的项目可以选择后清理。两个操作都需要独立的二次确认，扫描和拼接完成都不会自动删除素材。

确认拼接时只有两个字幕选项：

- `不生成字幕`：默认选项，保持原来的拼接速度。
- `TikTok 卡拉 OK 逐词高亮`：先生成无字幕成品，再按文件名中的销售国家语言使用本地 Whisper 真实转写并烧录到 MP4；当所有 `[音频文案]` 都明确标注无口播、无旁白和无对白时，不生成字幕。

成品输出到：

```text
$OPC_VAULT_ROOT/wiki/视频/成品视频/产品/脚本同名.mp4
```

扫描时仍会识别成品目录内旧的 `模型/日期/产品/脚本同名.mp4`，但新拼接的视频只写入产品目录。

## Agent 职责

- 9995 的片段生产工作台负责生成片段、图片并导出到待拼接目录。
- 9995 的片段合成工作台负责扫描、拼接、成品校验和已拼接素材清理。
- 清理前使用 FFprobe 确认成品有有效时长、视频轨和音频轨，并要求用户勾选“成品可以使用”。
- 清理仅删除待拼接脚本目录中的片段、图片和 `.product-lock.json`；保留 Markdown、`.exported.json` 和成品 MP4。
- 清理后导出记录写入 `upload_status: "已清理"` 和 `media_cleaned: true`。

## 离线边界

- 拼接与字幕生成不调用远程模型或 API。
- 页面不加载 CDN、远程字体或远程图片。
- 不通过 `npx`、`pnpm dlx` 或包管理器下载运行依赖。
- Node、FFmpeg、FFprobe、HyperFrames、Chrome 和 GSAP 均由 9995 镜像或本目录提供。
- Linux/Docker 和 Windows 使用本地 `faster-whisper`，macOS 使用 `mlx-whisper`；转写按文件名的销售国家语言执行，不上传音频。
- Docker 镜像包含字幕组件和开源字体，模型保存在持久工作目录的 `caption-models/` 下。首次安装或切换模型时需联网下载一次，之后转写只读取本地模型；重建容器不会丢失模型。
- 页面分别显示基础拼接环境和逐词字幕环境，缺少字幕组件或模型时仍可选择“不生成字幕”。
- HyperFrames 的更新检查、自动安装和遥测均关闭。

Docker 首次准备默认的 Whisper medium 模型：

```bash
docker compose exec video-generation python assembly/scripts/prepare_caption_model.py
```

macOS 本机安装字幕环境：

```bash
bash assembly/scripts/install_caption_runtime.sh
```

## 验证

```bash
bash scripts/validate_app.sh
```

# Script-Adaptation

Portable Codex skill for adapting finished product-video Markdown scripts into:

- full adaptation Markdown
- NanoBananaPro storyboard-grid JSON
- Veo batch-generation CSV
- a local web UI for batch script adaptation across Veo / Omni / Seedance / Minimax / Grok

## 9994 双线路入口

9994 统一提供“纯 AI 视频”和“AI＋实拍混剪”两条线路，混剪可筛选钩子、CTA 或全部。两条线路共用本目录最新的模型、提示词、分段、质检、复用和重试规则；全部五个模型均可选择。原 9999 只贡献混剪目录分类，不保留旧提示词、旧重试或黑屏静音填充规则。

纯 AI 路径保持不变。混剪读取 `AI实拍混剪/03复刻裂变脚本/<混剪-钩子|混剪-CTA>/<产品>/<来源脚本>/`，写入 `AI实拍混剪/04适配脚本/<模型>/<类型>/<产品>/<来源脚本>/`。已有输出、`_adaptation_status_log.json` 和源目录下 `.opc/adaptation_retirements.json` 继续按原路径识别。`HYBRID_SCRIPT_GENERATION_OUTPUT_ROOT` 可覆盖混剪输入，`HYBRID_<模型大写>_SCRIPT_ROOT` 可覆盖各模型输出。

页面在顶部切换线路，URL 和 API 使用 `content_line=pure_ai|hybrid`、`material_type=all|混剪-钩子|混剪-CTA`。省略参数时默认为纯 AI。列表、输出、配置选择与任务状态按线路隔离；混剪全类型提交时，每个任务根据来源路径固定类型。任务启动时捕获配置，切换页面或修改另一条线路不会改变正在运行任务的目录。

“已适配”同时核对来源脚本内容和适配请求。复刻覆盖同名脚本后，旧适配稿会显示“需重新适配”，并进入待处理列表；重新运行时不会复用旧版本。每份新适配稿旁的 `.md.provenance.json` 保存实际使用的来源路径和内容指纹。历史结果优先读取状态日志中的指纹，缺少指纹时按来源与输出的修改时间核对。页面读取列表时会核对已收录脚本，新增文件仍需点击“增量扫描”；旧稿保留，系统不会自动发起模型调用。

## Install

Copy this folder into your Codex skills directory:

```bash
mkdir -p ~/.codex/skills
cp -R Script-Adaptation ~/.codex/skills/
```

## Configure API Key

Create a local secrets file:

```bash
cd ~/.codex/skills/Script-Adaptation
cp software/Script-Adaptation-app/opc_engine/features/script_adaptation/agent_config/agent_secrets.example.json \
  software/Script-Adaptation-app/opc_engine/features/script_adaptation/agent_config/agent_secrets.local.json
```

Then fill `modelmesh_api_key`, or set:

```bash
export MODELMESH_API_KEY="your_key"
```

`agent_secrets.local.json` is ignored by Git.

## Run With Docker

```bash
cd software/Script-Adaptation-app
docker compose up -d --build
```

Open:

```text
http://127.0.0.1:8788
```

The bundled `docker-compose.yml` mounts the app into the container and also mounts the local product-script workspace used by this machine. If you run it on another machine, update these paths first:

- `software/Script-Adaptation-app/docker-compose.yml`
- `software/Script-Adaptation-app/opc_engine/features/script_adaptation/agent_config/agent_settings.json`

## Run Without Docker

```bash
cd ~/.codex/skills/Script-Adaptation
bash scripts/start_web.sh
```

Open:

```text
http://127.0.0.1:8788
```

## Validate

```bash
bash scripts/validate_app.sh
```

## Token And Retry Policy

- Existing valid adaptations are reused by default when the source script, target model, prompt, language, facts, and segment settings have not changed.
- Veo, Omni, Seedance, Minimax, and Grok load only their own prompt file. Only the current target-language rule is injected.
- Optional product context is reduced locally to a compact fact card; the full product document is not duplicated in the request.
- Adaptation and repair requests disable DeepSeek thinking mode and cap output at 32K tokens.
- Any number of selected scripts is accepted. Work is scheduled in batches of at most three, for example five scripts run as `3 + 2`.
- Valid scripts are retained immediately. Only failed scripts are retried, with retry batches shrinking from three to two to one.
- Once a model response exists, quality-control failures use exact local JSON replacements instead of asking the model to rewrite the full adaptation.
- When 9995 permanently deletes an archived production, this Agent reads the model-scoped retirement record from `03产品脚本/.opc/adaptation_retirements.json`. The original product script remains, while that model is shown as retired and excluded from automatic adaptation.

## Repository Safety

The repository intentionally excludes runtime data and private configuration:

- generated/adapted scripts under `software/Script-Adaptation-app/projects/`
- local output folders
- `agent_secrets.local.json`
- local logs, caches, and Python bytecode

Keep product scripts and API keys outside Git. Use `agent_secrets.example.json` as the template for local credentials.

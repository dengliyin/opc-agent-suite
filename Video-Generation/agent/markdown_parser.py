from __future__ import annotations

import re
from dataclasses import dataclass
from typing import List, Optional, Tuple


SEGMENT_RE = re.compile(r"^#\s*Segment\s+(\d+)\s*[：:]\s*(.*)$", re.MULTILINE)
A_HEADING = "## A. 人物造型参考板提示词"
B_HEADING = "## B. 故事板图片提示词"
A_HEADING_RE = re.compile(r"^#{1,6}\s*A[.．、]\s*人物造型参考板提示词\s*$")
B_HEADING_RE = re.compile(r"^#{1,6}\s*B[.．、]\s*(?:故事板图片提示词|Grok 视频片段提示词)\s*$")

VIDEO_AUDIO_LANGUAGE_GUARD = (
    "音频与语言控制规则：只允许使用脚本中[音频文案]字段明确给出的原文语言和原文内容；"
    "不得翻译、改写、补写、扩写或新增任何未在[音频文案]中出现的人声内容。"
    "当[音频文案]标记为无口播、仅音乐或仅环境声时，必须保持无人物口播、无旁白、无对白、无歌词；"
    "只允许与镜头动作一致的自然环境声。"
    "背景音乐只服从[背景音乐]字段；标记为无时不得生成背景音乐，"
    "标记了音乐氛围时只能生成与描述一致的无版权纯背景音乐，不得使用具体歌曲、歌手或受保护音乐。"
)

CAMERA_VISIBILITY_GUARD = (
    "拍摄设备可见性规则：脚本中的拍摄设备、固定方式和机位摆放只用于定义视角、景别和运动感；"
    "不得把拍摄设备、支撑物、固定物或其倒影作为画面内容生成。"
    "除非[做什么动作]明确要求角色操作拍摄设备，否则所有拍摄设备和支撑物必须保持在画面外。"
)

DIRECT_VIDEO_LAYOUT_GUARD = (
    "画面布局规则：始终使用单一全屏画面。"
    "禁止分屏、拼贴、网格、画中画、故事板版式或同时展示多个镜头。"
    "镜头只能按脚本时间顺序依次切换，任何时刻只能显示当前时间段对应的一个镜头。"
)

SEEDANCE_SHOT_RE = re.compile(r"^#{1,6}\s*\d+\s*[｜|].*$", re.MULTILINE)
SEEDANCE_CLEAN_FRAME_GUARD = (
    "始终使用单一9:16全屏画面，禁止分屏、拼贴、网格、画中画、标题栏、镜头编号、时间条、字幕或说明文字。"
)


@dataclass(frozen=True)
class CharacterRole:
    character_id: str
    description: str


@dataclass(frozen=True)
class Segment:
    index: int
    title: str
    time_range: str
    raw_text: str
    character_prompt: str
    storyboard_prompt: str

    @property
    def reuses_character(self) -> bool:
        prompt = self.character_prompt.strip()
        lowered = prompt.lower()
        if "复用" not in prompt or ("character" not in lowered and "人物图" not in prompt):
            return False
        if re.search(r"后续(?:段落|片段|镜头)?[^。；;\n]{0,24}复用", prompt):
            return False
        if "本段首次" in prompt or "首次出现" in prompt:
            return False
        if re.search(
            r"(?:^|[。；;\n])\s*(?:本段|当前片段|此段|本片段)\s*(?:将|继续|直接)?\s*复用",
            prompt,
            re.IGNORECASE,
        ):
            return True
        return bool(
            re.search(
                r"(?:本段|当前片段|此段|本片段)?[^。；;\n]{0,12}复用[^。；;\n]{0,24}(?:character[_-]?0*\d+|人物图)",
                prompt,
                re.IGNORECASE,
            )
        )

    @property
    def referenced_character_index(self) -> Optional[int]:
        indices = _character_indices(self.character_prompt)
        return indices[0] if indices else None

    @property
    def referenced_character_indices(self) -> Tuple[int, ...]:
        if not self.reuses_character:
            return ()
        return _character_indices(self.character_prompt)

    @property
    def character_generation_mode(self) -> str:
        match = re.search(r"^\s*生成方式\s*[：:]\s*(?P<mode>[^\n]+)$", self.character_prompt, re.MULTILINE)
        return match.group("mode").strip() if match else ""

    @property
    def character_reference_segment_indices(self) -> Tuple[int, ...]:
        match = re.search(r"^\s*参考来源\s*[：:]\s*(?P<sources>[^\n]+)$", self.character_prompt, re.MULTILINE)
        if match is None or match.group("sources").strip() == "无":
            return ()
        return tuple(
            dict.fromkeys(
                int(source.group(1))
                for source in re.finditer(r"Segment\s*0*(\d+)", match.group("sources"), re.IGNORECASE)
            )
        )

    @property
    def defined_character_indices(self) -> Tuple[int, ...]:
        prompt = self.character_prompt
        explicit: List[int] = []
        for match in re.finditer(r"角色\s*ID\s*[：:]\s*(?P<ids>[^\n]+)", prompt, re.IGNORECASE):
            explicit.extend(_character_indices(match.group("ids")))
        if explicit:
            return tuple(dict.fromkeys(explicit))
        if not self.reuses_character and re.search(r"本段首次|首次出现|本段生成|标记为", prompt):
            return _character_indices(prompt)
        return ()


def _character_indices(value: str) -> Tuple[int, ...]:
    return tuple(
        dict.fromkeys(
            int(match.group(1))
            for match in re.finditer(r"character[_-]?0*(\d+)", value or "", re.IGNORECASE)
        )
    )


def segment_character_roles(segment: Segment) -> List[CharacterRole]:
    """Read identities, not every character ID mentioned by a shot or reuse note."""
    prompt = segment.character_prompt.replace("**", "").strip()
    prompt = re.sub(
        r"(?m)^(\s*[^：:\n（）()]{1,24})[（(](character[_-]?0*\d+)[）)]\s*[：:]",
        r"\2（\1）：",
        prompt,
        flags=re.IGNORECASE,
    )
    if segment.character_generation_mode == "无人物场景" or re.search(r"^角色\s*ID\s*[：:]\s*无\s*$", prompt, re.MULTILINE):
        return []
    controls = re.compile(r"^\s*(?:角色\s*ID|生成方式|参考来源)\s*[：:]", re.IGNORECASE)
    id_fields = re.findall(r"^\s*角色\s*ID\s*[：:]\s*([^\n]+)", prompt, re.MULTILINE | re.IGNORECASE)
    separate_id_fields = len(id_fields) > 1 and all(len(_character_indices(field)) == 1 for field in id_fields)
    body_lines = []
    for line in prompt.splitlines():
        if controls.match(line):
            if separate_id_fields and re.match(r"^\s*角色\s*ID", line, re.IGNORECASE):
                body_lines.append(f"character_{_character_indices(line)[0]:02d}：")
            continue
        body_lines.append(line)
    body = "\n".join(body_lines).strip("\n- ")
    declared = segment.defined_character_indices or _character_indices(body)
    indices = declared or (1,)
    direct_reuse = segment.reuses_character or segment.character_generation_mode == "直接复用"
    has_individual_definitions = re.search(
        r"^\s*(?:#{1,6}\s*)?character[_-]?0*\d+\s*(?:[：:（(]|(?:为|是|约|沿用)\b)",
        body,
        re.MULTILINE | re.IGNORECASE,
    )
    if direct_reuse and not has_individual_definitions and "人物身份与当前外观" not in body:
        return [CharacterRole(f"character_{index:02d}", "") for index in indices]
    # A role definition may be a heading, a colon-delimited block, or inline prose.
    starts = list(re.finditer(r"character[_-]?0*(\d+)(?=\s|[：:（(])", body, re.IGNORECASE))
    descriptions = {}
    description_priority = {}
    for position, match in enumerate(starts):
        character_index = int(match.group(1))
        if character_index not in indices:
            continue
        end = starts[position + 1].start() if position + 1 < len(starts) else len(body)
        remainder = body[match.end() : end]
        line_prefix = body[body.rfind("\n", 0, match.start()) + 1 : match.start()]
        explicit = bool(
            re.match(r"\s*(?:[（(][^）)\n]+[）)]\s*)?[：:]", remainder)
            or re.fullmatch(r"\s*#{1,6}\s*", line_prefix)
        )
        priority = 1 if explicit else 0
        if description_priority.get(character_index, -1) >= priority:
            continue
        if not explicit and re.match(r"\s*(?:人物图|人物参考图|人物参考板|角色图)", remainder):
            continue
        value = remainder.lstrip(" \t：:\n#-，、")
        value = re.split(r"(?:^|(?<=[。\n]))\s*(?:整体画面|整体风格|画面内容|禁止事项)\s*[：:]?", value, maxsplit=1)[0]
        value = re.sub(r"\n\s*#{1,6}\s*$", "", value).strip()
        if value:
            descriptions[character_index] = value
            description_priority[character_index] = priority
    if len(indices) == 1 and not descriptions:
        descriptions[indices[0]] = body
    missing = [index for index in indices if not descriptions.get(index)]
    if missing and not direct_reuse:
        joined = "、".join(f"character_{index:02d}" for index in missing)
        raise ValueError(f"片段{segment.index}缺少独立角色描述：{joined}；请分别编写每个角色的外观，避免合并生成人物")
    return [CharacterRole(f"character_{index:02d}", descriptions.get(index, "")) for index in indices]


def character_source_segment_index(segments: List[Segment], segment: Segment) -> int:
    if not segment.reuses_character:
        return segment.index
    explicit_sources = segment.character_reference_segment_indices
    if explicit_sources:
        if len(explicit_sources) > 1:
            joined = "、".join(f"片段{index}" for index in explicit_sources)
            raise ValueError(f"直接复用只能读取一张人物参考板，当前指定了 {joined}")
        if explicit_sources[0] >= segment.index:
            raise ValueError(f"人物参考来源必须早于当前片段：Segment {explicit_sources[0]}")
        return explicit_sources[0]
    referenced = segment.referenced_character_indices
    if not referenced:
        return 1

    prior_segments = [candidate for candidate in segments if candidate.index < segment.index]
    source_indices: List[int] = []
    for character_index in referenced:
        source_index = next(
            (
                candidate.index
                for candidate in reversed(prior_segments)
                if character_index in candidate.defined_character_indices
            ),
            None,
        )
        if source_index is None and any(candidate.index == character_index for candidate in prior_segments):
            source_index = character_index
        if source_index is None:
            raise ValueError(f"未找到 character_{character_index:02d} 对应的人物参考板")
        if source_index not in source_indices:
            source_indices.append(source_index)

    if len(source_indices) > 1:
        joined = "、".join(f"片段{index}" for index in source_indices)
        raise ValueError(f"复用角色来自不同人物参考板（{joined}），无法作为一张人物图读取")
    return source_indices[0]


def parse_segments(markdown: str) -> List[Segment]:
    matches = list(SEGMENT_RE.finditer(markdown))
    segments: List[Segment] = []
    for position, match in enumerate(matches):
        block_start = match.start()
        block_end = matches[position + 1].start() if position + 1 < len(matches) else len(markdown)
        block = markdown[block_start:block_end].strip()
        character_prompt, storyboard_prompt = _extract_prompts(block)
        segments.append(
            Segment(
                index=int(match.group(1)),
                title=match.group(0).strip(),
                time_range=match.group(2).strip(),
                raw_text=block,
                character_prompt=character_prompt,
                storyboard_prompt=storyboard_prompt,
            )
        )
    return segments


def _extract_prompts(block: str) -> Tuple[str, str]:
    lines = block.splitlines()
    a_idx: Optional[int] = None
    b_idx: Optional[int] = None
    for idx, line in enumerate(lines):
        stripped = line.strip()
        if A_HEADING_RE.match(stripped):
            a_idx = idx
        elif B_HEADING_RE.match(stripped):
            b_idx = idx

    if a_idx is None:
        raise ValueError("未找到 A. 人物造型参考板提示词")
    if b_idx is None:
        raise ValueError("未找到 B. 故事板图片提示词 或 B. Grok 视频片段提示词")
    if b_idx <= a_idx:
        raise ValueError("B 提示词标题出现在 A 提示词标题之前")

    character_prompt = "\n".join(lines[a_idx + 1 : b_idx]).strip()
    storyboard_prompt = "\n".join(lines[b_idx + 1 :]).strip()
    return character_prompt, storyboard_prompt


def _ensure_background_music_field(value: str) -> str:
    """Keep existing eight-field adaptations usable by treating missing BGM as none."""
    blocks = re.split(r"(?=^#{1,6}\s*镜头\s*\d+\b)", str(value or ""), flags=re.MULTILINE)
    normalized: List[str] = []
    for block in blocks:
        if not re.match(r"^#{1,6}\s*镜头\s*\d+\b", block) or re.search(r"\[背景音乐\]", block):
            normalized.append(block)
            continue
        def add_background_music(match: re.Match[str]) -> str:
            audio = match.group("audio")
            background_music = "无版权音乐氛围" if re.search(r"仅音乐|仅保留背景音乐|背景音乐|\bBGM\b", audio, re.IGNORECASE) else "无"
            return f"{audio}\n- [背景音乐] {background_music}"

        block = re.sub(
            r"(?m)^(?P<audio>\s*[-*]\s*(?:\*\*)?\[音频文案\](?:\*\*)?\s*[：:]?.*)$",
            add_background_music,
            block,
            count=1,
        )
        normalized.append(block)
    return "".join(normalized)


def build_storyboard_image_prompt(segment: Segment) -> str:
    shot_match = re.search(r"^#{1,6}\s*镜头\s*\d+\b.*$", segment.storyboard_prompt, re.MULTILINE)
    if shot_match is None:
        raise ValueError(f"片段{segment.index}未找到镜头脚本，无法生成故事版图")
    shot_script = _ensure_background_music_field(segment.storyboard_prompt[shot_match.start() :].strip())
    return (
        f"生成一张竖版9:16的《Segment {segment.index}｜分镜故事板》逐镜头执行单。"
        f"本段时间为{segment.time_range}。输入图1只用于锁定产品外观；输入图2只用于锁定人物、特殊主体或场景一致性；"
        "两张参考图不得在成品中单独做成产品陈列区、人物陈列区或参考图展示区。"
        "页面顶部使用简洁标题栏；下方按时间顺序从上到下排列镜头行，镜头行数量必须与脚本完全一致。"
        "每个镜头行左侧为该镜头最有代表性的单一画面，右侧为白底信息区，最右侧为时长色条；"
        "左上角显示两位镜头编号，信息区显示完整起止时间，时长色条显示由起止时间计算出的准确时长。"
        "白底信息区必须严格按脚本原文依次显示九个字段：主体、在场景中、做什么动作、镜头语言、光线、细节、画面风格/氛围、音频文案、背景音乐。"
        "不得改名、合并、删减、增加或自行推断字段，也不得改成画面内容、动作/景别、构图、拍摄方式、声音、台词等另一套结构。"
        "九字段允许换行但不得截断；音频文案和背景音乐只显示在白底信息区，不得叠加到镜头画面中成为字幕或贴纸。"
        "每个镜头画面只表现一个代表性瞬间，不得使用无标注照片拼贴、九宫格、分屏、画中画、动作阶段拼贴、产品目录或促销信息图。"
        "保持相邻镜头的人物、产品、场景、持物手、光线、相对位置和运动方向连续。"
        "仅在脚本明确要求产品出镜的镜头中显示产品，产品外观必须与输入图1一致。\n\n"
        "当前片段镜头脚本：\n"
        f"{shot_script}"
    )


def build_video_prompt(segment: Segment) -> str:
    shot_match = re.search(r"^#{1,6}\s*镜头\s*\d+\b.*$", segment.raw_text, re.MULTILINE)
    if shot_match is None:
        raise ValueError(f"片段{segment.index}未找到镜头脚本，无法运行功能3")
    normalized_script = _ensure_background_music_field(segment.raw_text[shot_match.start() :].strip())
    return (
        "输入图片是一张导演使用的分镜故事板执行单，只用于理解镜头画面和镜头顺序，不是视频首帧，也不是成片画面。"
        "成片必须从00:00直接进入镜头1左侧代表画面，并按脚本时间依次切换为单一9:16全屏镜头。"
        "严禁在成片中出现、保留或动画化整张故事板、标题栏、白底信息区、文字、镜头编号、时间、时长色条、边框、多格排版或表格；"
        "不得从故事板整页开始后再放大、裁切或转场进入镜头。"
        "严格按照下面完整脚本中的镜头数量、起止时间、主体、场景、动作、镜头语言、光线、细节、画面风格、音频文案和背景音乐执行；"
        "不得省略、合并、重排或新增镜头。"
        "相邻镜头保持人物、产品、场景状态和动作衔接一致。"
        "音频文案只作为人声内容和节奏依据，背景音乐只作为声音轨要求；两者都不得生成字幕、贴纸或其他画面文字。"
        f"{VIDEO_AUDIO_LANGUAGE_GUARD}"
        f"{CAMERA_VISIBILITY_GUARD}"
        f"{DIRECT_VIDEO_LAYOUT_GUARD}"
        "画面自然真实，适合竖屏短视频带货。\n\n"
        "当前片段逐镜头脚本如下：\n"
        f"{normalized_script}"
    )


def build_direct_video_prompt(segment: Segment) -> str:
    shot_match = re.search(r"^#{1,6}\s*镜头\s*\d+\b.*$", segment.raw_text, re.MULTILINE)
    if shot_match is None:
        raise ValueError(f"片段{segment.index}未找到镜头脚本，无法运行功能4")
    shot_script = _ensure_background_music_field(segment.raw_text[shot_match.start() :].strip())
    technical_padding = _technical_padding_control(segment.raw_text)
    technical_padding_prompt = ""
    if technical_padding:
        technical_padding_prompt = (
            "\n固定时长技术占位要求（最高优先级）：\n"
            f"{technical_padding}\n"
            "只允许在“本段有效内容时长”内执行下面的镜头脚本；"
            "从“技术占位开始”到“模型片段时长”必须切换为纯黑画面并保持完全静音，"
            "不得出现人物、产品、字幕、贴纸、动作或转场内容。"
            "禁止通过慢动作、延长停留、重复动作、补充台词、增加空镜或新增剧情延长有效内容。\n"
        )
    return (
        "请根据第一张产品主参考图、第二张人物参考图和当前片段镜头脚本，直接生成一段真实商业带货短视频片段。"
        "第一张参考图是最高优先级的产品主参考图，用于强制锁定产品外观、颜色、结构、包装、Logo、标签和可见文字；"
        "第二张参考图只用于锁定人物外观、年龄、肤色、发型、脸部特征和整体气质，不得覆盖或改写第一张图中的产品。"
        "如果镜头脚本文字与第一张产品主参考图冲突，忽略冲突的产品文字描述，以第一张产品主参考图为准。"
        "必须严格按脚本中每个镜头的时间段、画面内容、人物动作、产品露出方式和镜头语言执行；"
        "不得省略任何镜头，不得重排镜头顺序，不得合并镜头，不得新增与脚本冲突的镜头。"
        "音频文案只作为镜头节奏和语境参考，不要生成字幕、贴纸或画面文字。"
        f"{VIDEO_AUDIO_LANGUAGE_GUARD}"
        f"{CAMERA_VISIBILITY_GUARD}"
        f"{DIRECT_VIDEO_LAYOUT_GUARD}"
        "画面自然真实，适合竖屏短视频带货。"
        f"{technical_padding_prompt}\n"
        "当前片段镜头脚本如下：\n"
        f"{shot_script}"
    )


def build_seedance_character_prompt(
    segment: Segment,
    *,
    has_identity_reference: bool,
    realism_style: str = "",
    role: Optional[CharacterRole] = None,
) -> str:
    roles = segment_character_roles(segment) if role is None else [role]
    if role is None:
        if len(roles) > 1:
            raise ValueError("人物单图生成必须指定一个独立角色")
        role = roles[0] if roles else None
    source_rule = (
        "本次仅使用从原片提取的拍摄质感文字，原片图片未作为生图输入。"
        "以下内容只约束摄影质感，不提供任何人物身份、五官、发型、服装、动作、构图或场景设计；"
        f"拍摄质感：{realism_style}\n"
        if realism_style
        else ""
    )
    if role is None:
        return (
            "生成一张竖版9:16、真实手机拍摄质感的无人物环境参考图。"
            "输入图1是产品参考图，本张环境参考图不展示产品或包装。"
            f"{source_rule}"
            "严格保持无人物场景，不得添加人物、脸、手、人体轮廓、镜中人或人形倒影；"
            "不得为了建立角色参考而虚构任何角色。保留自然环境光、轻微手机噪点和未经商业精修的日常质感。"
            "禁止分屏、拼贴、网格、编号、标签或可见文字。\n\n"
            f"无人物场景描述：\n{segment.character_prompt.strip()}"
        )
    identity_rule = (
        f"输入图2是此前已生成的同一角色 {role.character_id} 的独立身份图，必须保持该角色的身份、五官和体型；"
        "沿用已确定的脸型、眉眼鼻唇比例和个人特征，不得为了增加真实感重新设计五官、随机加痣或疤痕、"
        "改变年龄或把同一角色换成另一个人；只更新文字明确要求变化的造型和状态。"
        if has_identity_reference
        else "本段没有此前的新人物身份图，必须完全依据文字描述设计一个新人物；"
        "在文字未指定的五官细节上建立自然的个体差异，让脸型、眉眼、鼻唇比例形成一个独立且可信的人，"
        "不要套用统一的漂亮脸模板，也不要用固定的面部缺陷模板替代人物设计；首次确定的身份供后续同 ID 角色延续。"
    )
    return (
        f"本次只生成一个独立角色 {role.character_id} 的单张身份参考照片。"
        "照片为竖版9:16、来自真实手机视频的自然暂停帧，不是商业人像、广告摄影、写真或影棚照片。"
        "输入图1是产品参考图，只用于理解上下文，本张人物单图不得出现产品、包装或使用产品动作；"
        f"{source_rule}"
        f"{identity_rule}"
        "人物身份、年龄、性别、肤色、发型、服装和本段造型必须以以下文字描述为准；"
        "人物应像现实中的普通人：五官自然且不完全对称，保留这个角色独有的脸型、五官比例和个人特征；"
        "真实毛孔与皮肤细纹应随部位自然变化，不是覆盖全脸的均匀砂纸纹理；"
        "根据角色年龄、肤质和光线，适量呈现脸颊细绒毛、眼下细微纹理、嘴唇纹理、局部肤色变化，"
        "鼻翼或额头可有少量自然皮脂反光，发际线与零散发丝应有真实的疏密变化。"
        "这些细节不是必须逐项添加的瑕疵清单：不得给所有人统一加红鼻翼、痘印、黑眼圈、皱纹或油亮皮肤，"
        "不得刻意把年轻角色做老，也不得消除成熟角色已有的年龄特征；自然皮肤不等于脏乱或皮肤病。"
        "眼睛应有自然的眼睑结构、湿润感和适量环境反光，不要玻璃珠般的眼球、空洞凝视或过度锐利的虹膜；"
        "表情瞬间、唇形和可见牙齿应符合本人，不做统一露齿笑或标准瓷白牙。"
        "使用生活空间已有的环境光，保留温和的明暗与肤色过渡，不额外布置影棚灯、轮廓光或广告式柔光；"
        "曝光和白平衡服从场景及拍摄质感文字，不强制所有图都偏暖、低对比或低饱和。"
        "允许轻微手机颗粒、压缩感和局部曝光差异，但身份参考图的面部、眼睛轮廓及可见皮肤细节必须清楚；"
        "不得为了去 AI 感故意失焦、手抖、运动模糊、涂抹皮肤或添加大面积噪点，也不要以过度锐化换取清晰。"
        "人物表情松弛自然，不要标准广告式微笑；文字要求展示的身份特征、面部、发型或服装须清楚，不得被其他人遮挡。"
        "若文字明确仅手部、背影或戴口罩入镜，保留这些可见性限制，不得擅自补出正脸或虚构面貌。"
        "禁止美颜、磨皮、塑料皮肤、瓷娃娃皮肤、网红脸、统一脸型、过度对称五官、刻意放大明亮眼睛、完美牙齿、"
        "影棚布光、商业精修、广告模特姿势和摆拍式合影；禁止重复贴图式假毛孔、蜡质高光、液化瘦脸、"
        "杂志封面修饰、CG 渲染感和绘画质感；"
        "单图中不得出现其他角色、合影、镜中第二个人或背景路人；不得重复展示同一人物的多个角度。"
        "结果只能是一张自然完整画面，禁止分屏、拼贴、网格、画中画、文字说明或参考图版式。"
        "不要把角色编号画在图片里，编号由程序在拼板时统一添加。\n\n"
        f"当前唯一角色 {role.character_id} 的文字描述：\n"
        f"{role.description.strip()}\n\n"
        "最高优先级最终执行规则（覆盖上方角色描述中的冲突要求）：上述角色文字只用于提取人物的年龄、身份、肤色、五官、发型、"
        "服装、配饰和连续性状态；忽略其中关于人物造型参考板、左右并排展示、纯色背景、棚拍、标准正面照和摆拍姿势的要求。"
        "最终画面必须像第三方用普通手机在真实生活空间随手拍到的一帧，禁止自拍透视、持机手臂和人物展示板构图。"
        "不论描述中原先要求多少角色或多少角度，本次始终只展示当前唯一角色的一次完整可见外观。"
        "仅手部、背影或口罩遮挡的限制高于正面肖像要求，不得额外补脸、去口罩或补出未描述的身体部位。"
        "不得自动美化人物，不得把普通人改造成网红、模特或同一张模板脸，也不得统一套用歪鼻梁、大小鼻孔、后缩下巴等缺陷；"
        "脚本明确的人物特征仍须保留。身份连续性与可见性限制高于增加真实感细节，清晰身份图高于来源质感中的模糊要求。"
        "最终应是同一个具体的人在日常空间被手机清楚记录，而不是精修模特照、白底证件照或人为做旧的瑕疵展示照。"
    )


def _seedance_role_registry(segment: Segment) -> str:
    roles = segment_character_roles(segment)
    if not roles:
        return "本段为无人物场景，参考图仅锁定环境，不得凭空添加角色、脸、手或人物倒影。\n"
    entries = []
    for position, role in enumerate(roles):
        if len(roles) == 1:
            location = "唯一画格"
        elif len(roles) == 2:
            location = "左格" if position == 0 else "右格"
        else:
            location = f"第{position // 2 + 1}行第{position % 2 + 1}列"
        entries.append(f"{role.character_id}（{location}）：{role.description or '沿用此前同一角色身份'}")
    return (
        "角色身份索引：人物参考板的每格只对应一个角色，按以下编号和位置读取；"
        "不同角色不得合并、互换身份，不得因为参考板包含多人就让所有人同时出镜。"
        "每个镜头仅使用脚本指定的角色 ID；脚本使用人物称谓时，按下列唯一外观定义对应角色，不能随意交换。\n"
        + "\n".join(entries)
        + "\n参考板上的 character 编号、标签、格线、留白和整张拼板仅是身份索引，"
        "不得复制到故事板的镜头画面或最终视频，不得作为视频首帧，不得从整张参考板缩放进入镜头。\n"
    )


def _seedance_shot_script(segment: Segment) -> str:
    match = SEEDANCE_SHOT_RE.search(segment.storyboard_prompt)
    if match is None:
        raise ValueError(f"片段{segment.index}未找到 Seedance 镜头脚本")
    return segment.storyboard_prompt[match.start() :].strip()


def build_seedance_storyboard_image_prompt(segment: Segment) -> str:
    return (
        "生成一张竖版9:16的写实分镜故事板图片。输入图1锁定产品外观，输入图2锁定新人物身份。"
        "严格按下面镜头脚本的时间顺序排布，每个镜头只显示一个代表性瞬间；保持人物、产品、场景和动作连续。"
        "不得复制原爆款人物身份，不得加入脚本没有的品牌、文字、促销信息或产品功能。\n\n"
        f"{_seedance_role_registry(segment)}\n"
        "当前Segment镜头脚本：\n"
        f"{_seedance_shot_script(segment)}"
    )


def build_seedance_video_prompt(segment: Segment) -> str:
    return (
        "按照输入的故事版图片和下方镜头脚本生成视频。故事版只用于理解画面、动作和镜头顺序，不得把整张故事板版式放进成片。"
        f"{SEEDANCE_CLEAN_FRAME_GUARD}"
        "角色参考板的 character 编号、标签、格线和整张拼板不得进入成片；角色编号只用于身份对应。"
        "镜头只能按时间顺序切换，任何时刻只能显示当前镜头；保持人物身份、产品外观、场景状态和运动方向连续。"
        "严格执行脚本中的画面、动作/景别、构图、拍摄方式、声音、台词和时间，不得新增、合并、重排或延长剧情。"
        f"{CAMERA_VISIBILITY_GUARD}"
        "画面应为自然真实的手机实拍短视频质感。\n\n"
        "当前Segment镜头脚本：\n"
        f"{_seedance_shot_script(segment)}"
    )


def build_seedance_direct_video_prompt(segment: Segment) -> str:
    return (
        "根据第一张产品参考图、第二张新人物图和下方镜头脚本直接生成视频。"
        "产品外观以第一张图为准，新人物身份以第二张带角色编号的人物参考板为准。"
        "始终使用单一9:16全屏画面，禁止分屏、拼贴、网格、画中画、故事板版式、字幕或说明文字。"
        "镜头只能按时间顺序切换，任何时刻只能显示当前镜头；严格执行脚本时间、动作、声音和台词。"
        f"{CAMERA_VISIBILITY_GUARD}"
        "画面应为自然真实的手机实拍短视频质感。\n\n"
        f"{_seedance_role_registry(segment)}\n"
        "当前Segment镜头脚本：\n"
        f"{_seedance_shot_script(segment)}"
    )


def _technical_padding_control(raw_text: str) -> str:
    lines: List[str] = []
    field_labels = (
        "原脚本总时长",
        "本段有效内容时长",
        "有效内容结束",
        "技术占位开始",
        "技术占位时长",
        "模型片段时长",
    )
    marker_found = False
    for line in str(raw_text or "").splitlines():
        stripped = line.strip()
        if A_HEADING_RE.match(stripped):
            break
        if any(re.match(rf"^-?\s*{re.escape(label)}[：:]", stripped) for label in field_labels):
            lines.append(stripped)
        elif stripped == "[TECHNICAL_PADDING: BLACK_SILENT]":
            lines.append(stripped)
            marker_found = True
        elif stripped.startswith("技术占位为纯黑画面"):
            lines.append(stripped)
    return "\n".join(lines) if marker_found else ""

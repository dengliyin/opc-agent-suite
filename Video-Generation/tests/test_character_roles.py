import pytest

from agent.markdown_parser import (
    CharacterRole,
    Segment,
    build_seedance_character_prompt,
    build_seedance_direct_video_prompt,
    build_seedance_storyboard_image_prompt,
    build_seedance_video_prompt,
    segment_character_roles,
)


def segment_with(prompt: str) -> Segment:
    return Segment(
        index=1,
        title="Segment 1",
        time_range="00:00.000–00:15.000",
        raw_text=prompt,
        character_prompt=prompt,
        storyboard_prompt="### 01｜介绍\n画面内容：character_02 站在 character_01 旁边。",
    )


FOUR_ROLES = """角色ID：character_01, character_02, character_03, character_04
生成方式：首次生成
参考来源：无
本段需要展示四位角色。
character_01：四十岁男性，花白短发，黑色围布。
character_02：戴黑色手套的成年操作者，深蓝工作服。
character_03：五十岁女性，长卷发，青绿色浴袍。
character_04：长发女性，戴口罩，白色理发店工作服。
整体画面为竖版9:16角色参考板。
"""


def test_four_character_definitions_are_separate_and_ordered() -> None:
    roles = segment_character_roles(segment_with(FOUR_ROLES))

    assert [role.character_id for role in roles] == [f"character_{index:02d}" for index in range(1, 5)]
    assert roles[0].description == "四十岁男性，花白短发，黑色围布。"
    assert roles[3].description == "长发女性，戴口罩，白色理发店工作服。"
    assert all("整体画面" not in role.description for role in roles)


def test_role_ids_normalize_and_deduplicate_without_merging_people() -> None:
    segment = segment_with("""角色ID：Character-4、character_1、character_04
Character-4：长发成年女性。
character_1：短发成年男性。
""")

    roles = segment_character_roles(segment)

    assert [role.character_id for role in roles] == ["character_04", "character_01"]


def test_inline_identity_paragraphs_do_not_include_other_roles_or_layout() -> None:
    segment = segment_with("""角色ID：character_01、character_02、character_03
生成方式：状态更新
参考来源：Segment 1
人物身份与当前外观：character_01 沿用 Segment 1 造型，深棕肤色，湿润双手。character_02 为新角色合并：黑色短发男子，蓝白翻领上衣。character_03 为新角色合并：长直发女性，蓝白长袖外套。画面内容：分别展示三位角色。禁止事项：无产品。
""")

    roles = segment_character_roles(segment)

    assert len(roles) == 3
    assert roles[0].description == "沿用 Segment 1 造型，深棕肤色，湿润双手。"
    assert "蓝白翻领上衣" in roles[1].description
    assert "画面内容" not in roles[2].description
    assert all("character_" not in role.description for role in roles)


def test_markdown_headings_and_repeated_role_fields() -> None:
    headings = segment_with("""角色ID：character_01, character_02
### **character_01**
短发男性，灰色T恤。
### **character_02**
长发女性，白色衬衫。
""")
    repeated = segment_with("""角色ID：character_01
生成方式：首次生成
短发男性，灰色T恤。
角色ID：character_02
生成方式：首次生成
长发女性，白色衬衫。
""")

    for segment in (headings, repeated):
        roles = segment_character_roles(segment)
        assert len(roles) == 2
        assert roles[0].description == "短发男性，灰色T恤。"
        assert roles[1].description == "长发女性，白色衬衫。"


def test_parenthesized_role_aliases_are_kept_for_downstream_shot_mapping() -> None:
    segment = segment_with("""角色ID：character_01、character_02
**character_01（人物A／使用者）：** 短发女性，灰色家居服。
**character_02（人物B／家人协助者）：** 长发女性，白色围裙。
""")

    roles = segment_character_roles(segment)

    assert len(roles) == 2
    assert roles[0].description == "（人物A／使用者）： 短发女性，灰色家居服。"
    assert "人物B／家人协助者" in roles[1].description
    assert "人物A／使用者" in build_seedance_direct_video_prompt(segment)
    alias_first = segment_with("角色ID：character_01、character_02\n人物A（character_01）：短发女性。\n人物B（character_02）：长发女性。")
    alias_first_roles = segment_character_roles(alias_first)
    assert alias_first_roles[0].description == "（人物A）：短发女性。"
    assert alias_first_roles[1].description == "（人物B）：长发女性。"


def test_single_role_legacy_prompt_preserves_hands_only() -> None:
    segment = segment_with("""角色ID：character_01
生成方式：首次生成
参考来源：无
仅展示拍摄者双手及前臂，暖棕肤色，戴银色手链，不露脸。
""")
    role = segment_character_roles(segment)[0]
    prompt = build_seedance_character_prompt(segment, role=role, has_identity_reference=False)

    assert role.description == "仅展示拍摄者双手及前臂，暖棕肤色，戴银色手链，不露脸。"
    assert "仅手部、背影或口罩遮挡的限制高于正面肖像要求" in prompt
    assert segment_character_roles(segment_with("普通成年男性，短发。")) == [CharacterRole("character_01", "普通成年男性，短发。")]


def test_ambiguous_multi_role_prompt_fails_before_generation() -> None:
    segment = segment_with("角色ID：character_01, character_02\n两个人物在理发店合影。")

    with pytest.raises(ValueError, match="缺少独立角色描述"):
        segment_character_roles(segment)
    with pytest.raises(ValueError, match="必须指定一个独立角色"):
        build_seedance_character_prompt(segment_with(FOUR_ROLES), has_identity_reference=False)


def test_direct_reuse_can_defer_descriptions_to_previous_assets() -> None:
    segment = segment_with("角色ID：character_01、character_02\n生成方式：直接复用\n参考来源：Segment 1\n本段直接复用人物图。")

    assert segment_character_roles(segment) == [CharacterRole("character_01", ""), CharacterRole("character_02", "")]
    for ids in ("character_01", "character_01、character_02"):
        control_only = segment_with(f"角色ID：{ids}\n生成方式：直接复用\n参考来源：Segment 1\n本段复用 {ids} 人物图，不需要重新生成。")
        assert all(role.description == "" for role in segment_character_roles(control_only))


def test_explicit_role_definitions_override_earlier_reuse_prose() -> None:
    segment = segment_with("""角色ID：character_01、character_02
生成方式：首次生成
参考来源：Segment 1
本段复用 character_01 人物图，并新增以下角色。
character_01：成年男性，黑色上衣。
character_02：成年女性，绿色上衣。
""")

    assert segment_character_roles(segment) == [
        CharacterRole("character_01", "成年男性，黑色上衣。"),
        CharacterRole("character_02", "成年女性，绿色上衣。"),
    ]


def test_single_role_prompt_never_contains_another_role_description() -> None:
    segment = segment_with(FOUR_ROLES)
    roles = segment_character_roles(segment)

    for role in roles:
        prompt = build_seedance_character_prompt(segment, role=role, has_identity_reference=True, realism_style="轻微噪点、局部曝光不均")
        assert role.character_id in prompt
        assert role.description in prompt
        assert "原片图片未作为生图输入" in prompt
        assert "拍摄质感：轻微噪点、局部曝光不均" in prompt
        assert "输入图2是此前已生成的同一角色" in prompt
        assert "输入图3" not in prompt
        assert "商业精修" in prompt
        assert "不要把角色编号画在图片里" in prompt
        for other in roles:
            if other != role:
                assert other.description not in prompt
                assert other.character_id not in prompt


def test_realistic_skin_details_are_specific_but_not_a_uniform_defect_template() -> None:
    segment = segment_with("角色ID：character_01\ncharacter_01：25岁成年女性，自然日常妆容。")
    prompt = build_seedance_character_prompt(segment, has_identity_reference=False)

    for detail in ("脸颊细绒毛", "嘴唇纹理", "自然皮脂反光", "发际线与零散发丝", "假毛孔", "空洞凝视"):
        assert detail in prompt
    assert "根据角色年龄、肤质和光线" in prompt
    assert "不是必须逐项添加的瑕疵清单" in prompt
    assert "不得刻意把年轻角色做老" in prompt
    assert "自然皮肤不等于脏乱或皮肤病" in prompt
    assert "不得统一套用歪鼻梁、大小鼻孔、后缩下巴等缺陷" in prompt
    assert "白底证件照" in prompt.split("而不是")[-1]


def test_new_identity_is_designed_once_while_existing_identity_is_not_redesigned() -> None:
    segment = segment_with("角色ID：character_01\ncharacter_01：50岁成年男性，花白短发。")
    first = build_seedance_character_prompt(segment, has_identity_reference=False)
    update = build_seedance_character_prompt(segment, has_identity_reference=True)

    assert "首次确定的身份供后续同 ID 角色延续" in first
    assert "在文字未指定的五官细节上建立自然的个体差异" in first
    assert "首次确定的身份供后续同 ID 角色延续" not in update
    assert "不得为了增加真实感重新设计五官" in update
    assert "只更新文字明确要求变化的造型和状态" in update
    assert "随机加痣或疤痕" in update


def test_clear_identity_features_override_blurry_source_style_and_role_instructions() -> None:
    segment = segment_with("角色ID：character_01\ncharacter_01：成年男性，白底标准照，刻意模糊脸部。")
    prompt = build_seedance_character_prompt(segment, has_identity_reference=False, realism_style="轻微运动模糊、轻微偏暖白平衡")

    assert "面部、眼睛轮廓及可见皮肤细节必须清楚" in prompt
    assert "不得为了去 AI 感故意失焦、手抖、运动模糊" in prompt
    assert "不强制所有图都偏暖、低对比或低饱和" in prompt
    assert prompt.rfind("清晰身份图高于来源质感中的模糊要求") > prompt.find("当前唯一角色 character_01 的文字描述")


def test_consumers_receive_labeled_role_mapping_without_layout_leakage() -> None:
    segment = segment_with(FOUR_ROLES)

    for prompt in (build_seedance_storyboard_image_prompt(segment), build_seedance_direct_video_prompt(segment)):
        assert "character_01（第1行第1列）" in prompt
        assert "character_04（第2行第2列）" in prompt
        assert "不得因为参考板包含多人就让所有人同时出镜" in prompt
        assert "不得复制到故事板的镜头画面或最终视频" in prompt
        assert prompt.endswith(segment.storyboard_prompt)
    assert "角色参考板的 character 编号、标签、格线和整张拼板不得进入成片" in build_seedance_video_prompt(segment)


def test_no_person_scenes_do_not_invent_ids_or_people() -> None:
    segment = segment_with("角色ID：无\n生成方式：无人物场景\n参考来源：无\n空置的普通浴室，柔和室内光线。")

    assert segment_character_roles(segment) == []
    prompt = build_seedance_character_prompt(segment, has_identity_reference=False)
    assert "不得添加人物、脸、手" in prompt
    assert "character_01" not in prompt
    assert "本段为无人物场景" in build_seedance_direct_video_prompt(segment)

from pathlib import Path

import pytest


STATIC_ROOT = Path(__file__).resolve().parents[1] / "static"


@pytest.mark.parametrize("provider", ["seedance", "minimax"])
def test_source_realism_is_an_optional_batch_text_extraction(provider):
    source = (STATIC_ROOT / f"{provider}.html").read_text(encoding="utf-8")

    assert 'id="batchSourceReferenceToggle" type="checkbox"' in source
    assert "本批提取原片拍摄质感" in source
    assert "视频解析模型”提取光线、纹理、噪点等文字并缓存" in source
    assert "原人物的脸、体型、服装和场景不传给生图模型" in source
    assert "不勾选则不分析原图" in source
    assert "已有图片不会因升级自动重做" in source
    assert "勾选并运行功能1" in source
    assert "realism-text-only-20261110" in source


def test_source_photo_preview_is_not_presented_as_an_identity_input():
    source = (STATIC_ROOT / "app.js").read_text(encoding="utf-8")

    assert "原片拍摄质感来源" in source
    assert "查看质感来源图" in source
    assert "原图仅供查看和提取拍摄质感文字，不上传给人物生图模型" in source

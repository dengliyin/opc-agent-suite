from __future__ import annotations

import argparse
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from opc_engine.features.script_generation import generate_product_script as engine
from opc_engine.features.script_generation import script_generation_agent_web as web


class ContentLineTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.pure_refs = self.root / "pure" / "02参考脚本"
        self.hybrid_refs = self.root / "hybrid" / "02解析脚本"
        self.pure_out = self.root / "pure" / "03产品脚本"
        self.hybrid_out = self.root / "hybrid" / "03复刻裂变脚本"
        self.product = self.root / "P1-产品信息.md"
        self.product.write_text("# P1", encoding="utf-8")
        self.pure_ref = self.pure_refs / "P1" / "US-author-1234567890123456789.md"
        self.hybrid_ref = self.hybrid_refs / "混剪-钩子" / "P1" / self.pure_ref.name
        for reference in (self.pure_ref, self.hybrid_ref):
            reference.parent.mkdir(parents=True)
            reference.write_text("镜头 1 (00:00.000 - 00:03.000)\n", encoding="utf-8")
        for name, value in (
            ("HOT_SCRIPT_SOURCE_ROOT", self.pure_refs),
            ("SCRIPT_OUTPUT_SOURCE_ROOT", self.pure_out),
            ("HYBRID_INPUT_ROOT", self.hybrid_refs),
            ("HYBRID_OUTPUT_ROOT", self.hybrid_out),
            ("PRODUCT_INFO_SOURCE_DIR", self.root),
            ("LOCAL_INPUTS_PATH", self.root / "config" / "inputs.json"),
            ("LOCAL_MODEL_SETTINGS_PATH", self.root / "config" / "model.json"),
        ):
            patcher = patch.object(web, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.addCleanup(self.temp.cleanup)

    def payload(self, line):
        return {
            "content_line": line,
            "script_product_document_path": str(self.product),
            "script_reference_script_path": str(self.hybrid_ref if line == "hybrid" else self.pure_ref),
            "material_type": "混剪-钩子" if line == "hybrid" else "",
        }

    def test_hybrid_output_and_validation_are_bound_to_reference_type_and_product(self):
        payload = web.normalize_line_inputs({**self.payload("hybrid"), "output_dir": str(self.pure_out)})
        expected = self.hybrid_out / "混剪-钩子" / "P1" / self.hybrid_ref.stem
        self.assertEqual(Path(payload["output_dir"]), expected)
        with self.assertRaisesRegex(ValueError, "类型"):
            web.normalize_line_inputs({**self.payload("hybrid"), "material_type": "混剪-CTA"})
        with self.assertRaisesRegex(ValueError, "产品目录"):
            web.normalize_line_inputs({**self.payload("hybrid"), "script_product_document_path": str(self.root / "P2.md")})
        with self.assertRaisesRegex(ValueError, "混剪脚本必须"):
            web.normalize_line_inputs({**self.payload("hybrid"), "script_reference_script_path": str(self.pure_ref)})
        with self.assertRaisesRegex(ValueError, "混剪参考脚本"):
            web.normalize_line_inputs({**self.payload("pure_ai"), "script_reference_script_path": str(self.hybrid_ref)})

    def test_each_line_saves_its_own_input_selection(self):
        with patch.object(web, "migrate_legacy_local_configs"), patch.object(web, "state_payload", return_value={}), patch.object(web, "set_runtime_overrides"):
            web.save_state(self.payload("pure_ai"))
            web.save_state(self.payload("hybrid"))
        pure = json.loads(web.line_inputs_path("pure_ai").read_text())
        hybrid = json.loads(web.line_inputs_path("hybrid").read_text())
        self.assertEqual(pure["script_reference_script_path"], str(self.pure_ref))
        self.assertEqual(hybrid["script_reference_script_path"], str(self.hybrid_ref))
        self.assertNotEqual(pure["output_dir"], hybrid["output_dir"])

    def test_queue_captures_line_output_prompts_and_api_before_other_line_is_selected(self):
        job = web.GenerationJob()
        with patch.object(web, "line_config", return_value={}), patch.object(web, "save_state"), patch.object(web, "get_prompt_template", return_value="latest clone"), patch.object(web, "get_mutation_prompt_template", return_value="latest mutation"), patch.object(web, "load_profile", return_value={"base_url": "https://api.example", "model": "text-model", "api_key": "private"}), patch.object(job, "_schedule"):
            job.start(self.payload("hybrid"))
            job.start(self.payload("pure_ai"))
        first = job.tasks[1]["payload"]
        second = job.tasks[2]["payload"]
        self.assertEqual(first["content_line"], "hybrid")
        self.assertEqual(first["script_generation_prompt_snapshot"], "latest clone")
        self.assertEqual(first["modelmesh_api_key"], "private")
        self.assertNotEqual(first["output_dir"], second["output_dir"])
        self.assertEqual(job.snapshot()["tasks"][1]["material_type"], "混剪-钩子")
        self.assertNotIn("private", json.dumps(job.snapshot()))

    def test_existing_output_counts_and_cleanup_do_not_cross_lines(self):
        pure_dir = self.pure_out / "P1"
        hybrid_dir = web.hybrid_output_dir(self.hybrid_ref)
        stem = "裂变-P1-US-author-1234567890123456789"
        for directory in (pure_dir, hybrid_dir):
            directory.mkdir(parents=True)
            (directory / f"{stem}.md").write_text("variant")
            (directory / f"{stem}.raw.json").write_text("{}")
        pure = web.library_payload({"content_line": "pure_ai"})
        hybrid = web.library_payload({"content_line": "hybrid"})
        self.assertEqual(pure["references"][0]["status"]["mutation_count"], 1)
        self.assertEqual(hybrid["references"][0]["status"]["mutation_count"], 1)
        with patch.object(web, "load_snapshot", return_value=None):
            result = web.clear_mutation_outputs_for_references([str(self.hybrid_ref)], running=False, line="hybrid")
        self.assertEqual(result["deleted"], [str((hybrid_dir / f"{stem}.md").resolve())])
        self.assertTrue((pure_dir / f"{stem}.md").exists())
        self.assertTrue((hybrid_dir / f"{stem}.raw.json").exists())
        output, _raw = engine.unique_script_output_paths(hybrid_dir, stem)
        self.assertEqual(output.name, f"{stem}_002.md")

    def test_hybrid_uses_the_same_latest_clone_and_missing_clone_behaviour(self):
        config = {**self.payload("hybrid"), "output_dir": str(web.hybrid_output_dir(self.hybrid_ref))}
        args = argparse.Namespace(enable_mutation=False, dry_run=False, output_dir=config["output_dir"])
        with patch.object(engine, "generate_validated_clone", return_value=("new", {}, "api", "text")) as generate:
            self.assertEqual(engine.run_script_pipeline(config, args)[0], "new")
            generate.assert_called_once_with(config, args)
        args.enable_mutation = True
        with self.assertRaisesRegex(RuntimeError, "请先取消勾选"):
            engine.run_script_pipeline(config, args)
        self.assertFalse(Path(config["output_dir"]).exists())

    def test_outputs_follow_current_selection_and_do_not_reuse_another_selection_cache(self):
        snapshots = {}
        p2 = self.root / "P2-产品信息.md"
        p2.write_text("P2")
        p2_ref = self.pure_refs / "P2" / self.pure_ref.name
        p2_ref.parent.mkdir(parents=True)
        p2_ref.write_text("reference")
        second_ref = self.pure_refs / "P1" / "US-other-9999999999999999999.md"
        second_ref.write_text("reference")
        cta_ref = self.hybrid_refs / "混剪-CTA" / "P1" / self.hybrid_ref.name
        cta_ref.parent.mkdir(parents=True)
        cta_ref.write_text("reference")
        selections = [
            self.payload("pure_ai"),
            {**self.payload("pure_ai"), "script_product_document_path": str(p2), "script_reference_script_path": str(p2_ref)},
            {**self.payload("pure_ai"), "script_reference_script_path": str(second_ref)},
            self.payload("hybrid"),
            {**self.payload("hybrid"), "material_type": "混剪-CTA", "script_reference_script_path": str(cta_ref)},
        ]
        for selection in selections:
            directory = web.script_output_roots(selection)[0]
            directory.mkdir(parents=True, exist_ok=True)
            _country, author, source_id = web.reference_country_author_and_video_id(Path(selection["script_reference_script_path"]))
            product = web.product_name_from_path(selection["script_product_document_path"])
            (directory / f"复刻-{product}-US-{author}-{source_id}.md").write_text("output")

        def refresh(namespace, key, builder):
            snapshots[(namespace, key)] = builder()
            return snapshots[(namespace, key)]

        with patch.object(web, "line_config", side_effect=lambda line: self.payload(line)), patch.object(web, "refresh_snapshot", side_effect=refresh), patch.object(web, "cached_or_empty", side_effect=lambda namespace, key, empty: snapshots.get((namespace, key), empty())), patch.object(web, "list_script_outputs", wraps=web.list_script_outputs) as scan:
            for selection in selections:
                line = selection["content_line"]
                before = scan.call_count
                unseen = web.cached_script_outputs(False, line, selection)
                self.assertEqual(unseen["outputs"], [])
                self.assertEqual(scan.call_count, before)
                refreshed = web.cached_script_outputs(True, line, selection)
                self.assertEqual(len(refreshed["outputs"]), 1)
                self.assertEqual(Path(refreshed["root"]).resolve(), web.script_output_roots(selection)[0].resolve())
                cached = web.cached_script_outputs(False, line, selection)
                self.assertEqual(cached["outputs"], refreshed["outputs"])
            empty_selection = {"script_product_document_path": str(self.product), "script_reference_script_path": "", "script_reference_analysis_path": ""}
            self.assertEqual(web.cached_script_outputs(False, "pure_ai", empty_selection)["outputs"], [])
        self.assertEqual(len(snapshots), len(selections))


if __name__ == "__main__":
    unittest.main()

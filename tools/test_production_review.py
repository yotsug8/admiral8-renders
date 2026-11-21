import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from tools.blender.run_render_job import check_production_review, run_job
from tools.review_gate import sha256


class ProductionReviewTests(unittest.TestCase):
    def test_pending_probe_stops_before_tool_checks_or_render(self):
        with patch('tools.blender.run_render_job.read_job', return_value=({}, Path('scene.blend'), Path('draft'), None)), \
                patch('tools.review_gate.validate', return_value=['motion: sampled only']), \
                patch('tools.blender.run_render_job.check_tools') as programs, \
                patch('tools.blender.run_render_job.render_job') as render:
            with TemporaryDirectory() as folder:
                project = Path(folder) / 'project.json'
                project.write_text('{}')
                with self.assertRaisesRegex(ValueError, 'sampled only'):
                    run_job(Path('job.json'), review_project=project)
            programs.assert_not_called()
            render.assert_not_called()

    def test_probe_for_another_scene_is_rejected_even_when_both_hashes_match(self):
        with TemporaryDirectory() as folder:
            root = Path(folder)
            approved, target = root / 'approved.blend', root / 'target.blend'
            approved.write_bytes(b'identical scene')
            target.write_bytes(approved.read_bytes())
            project = root / 'project.json'
            project.write_text(json.dumps({'review': {'preview': {'artifacts': [
                {'role': 'source', 'path': approved.name, 'sha256': sha256(approved)}
            ]}}}))
            with patch('tools.review_gate.validate', return_value=[]):
                with self.assertRaisesRegex(ValueError, 'другой сцене'):
                    check_production_review(project, target)
                check_production_review(project, approved)

    def test_scene_changed_after_probe_is_rejected(self):
        with TemporaryDirectory() as folder:
            root = Path(folder)
            source = root / 'scene.blend'
            source.write_bytes(b'pose A')
            project = root / 'project.json'
            project.write_text(json.dumps({'review': {'preview': {'artifacts': [
                {'role': 'source', 'path': source.name, 'sha256': sha256(source)}
            ]}}}))
            source.write_bytes(b'pose B')
            with patch('tools.review_gate.validate', return_value=[]):
                with self.assertRaisesRegex(ValueError, 'изменилась'):
                    check_production_review(project, source)

import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from tools import project_map


class MapTests(unittest.TestCase):
    def test_state_pipe_preserves_the_language_of_the_handoff(self):
        raw = subprocess.check_output(
            [sys.executable, '-B', project_map.__file__, '--state'],
            env={**os.environ, 'PYTHONIOENCODING': 'ascii'})
        state = json.loads(raw.decode('utf-8'))
        catalog = project_map.ROOT / 'examples/quality_regressions.json'
        self.assertEqual(state['portable_next_trial'],
                         json.loads(catalog.read_text(encoding='utf-8'))['next_trial'])

    def test_restore_distinguishes_clean_checkout_and_broken_local_pointer(self):
        with TemporaryDirectory() as folder:
            root = Path(folder)
            (root/'examples').mkdir()
            (root/'examples/quality_regressions.json').write_text(json.dumps({'next_trial': {'id': 'skin'}}))
            clean = project_map.recovery_state(root)
            self.assertEqual(clean['mode'], 'clean_checkout')
            self.assertEqual(clean['portable_next_trial']['id'], 'skin')
            out = root/'out'
            out.mkdir()
            pointer = out/'workspace.json'
            pointer.write_text(json.dumps({'active_project': '../project.json'}))
            with self.assertRaises(ValueError):
                project_map.recovery_state(root)
            pointer.write_text(json.dumps({'active_project': 'engine/project.json'}))
            with self.assertRaises(FileNotFoundError):
                project_map.recovery_state(root)
            target = out/'engine/project.json'
            target.parent.mkdir()
            target.write_text(json.dumps(dict(id='example', status='closed', next_step='new task')))
            local = project_map.recovery_state(root)
            self.assertEqual(local['active_project']['next_step'], 'new task')
            self.assertEqual(local['active_project']['file'], 'out/engine/project.json')

    def test_release_without_git_excludes_local_data(self):
        with TemporaryDirectory() as folder:
            root = Path(folder)
            for name in ['tools/example.py', 'cache/secret.py', 'out/source.py', '.venv/library.py']:
                path = root / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text('')
            with patch.object(project_map, 'ROOT', root), patch.object(
                    project_map.subprocess, 'check_output', side_effect=subprocess.CalledProcessError(128, 'git')):
                self.assertEqual(project_map.tracked_files(), ['tools/example.py'])

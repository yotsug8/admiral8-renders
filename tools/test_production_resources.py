import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

from tools import production_resources as resources


class ProductionResourceTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.custom = self.root/'custom'
        self.custom.mkdir()
        self.patch = patch.object(resources,'RESOURCES',self.root/'empty-cache')
        self.patch.start()
        self.addCleanup(self.patch.stop)
        env = patch.dict(resources.os.environ,{'A8_ASSET_LIBRARIES':''})
        env.start()
        self.addCleanup(env.stop)

    def test_native_cues_are_in_prompt_order_and_unrelated_assets_stay_out(self):
        cast, evidence = resources.discover('Робот шагает и машет, без фонаря.')
        self.assertEqual([a['name'] for a in cast['selected']],['Robot Expressive'])
        self.assertEqual([c['name'] for c in cast['selected'][0]['performance']],['Walking','Wave'])
        self.assertFalse(cast['acquire'])
        self.assertFalse(evidence['issues'])
        self.assertFalse(resources.discover('A cloud drifts through an open sky.')[0]['selected'])

    def test_pinned_online_choices_and_authorship(self):
        cast, evidence = resources.discover('Лиса оглядывается возле фонаря.')
        self.assertEqual(set(cast['acquire']),{'Fox','Lantern'})
        self.assertEqual(len(evidence['available_to_fetch']),2)
        self.assertFalse(resources.discover('No Fox. Without Lantern.')[0]['acquire'])

    def test_registry_paths_are_relative_to_the_registry_and_absolute_paths_still_work(self):
        registry = resources.RESOURCES / 'production/libraries.json'
        relative = registry.parent / 'local-library'
        relative.mkdir(parents=True)
        resources.write(registry, {'libraries': ['local-library', str(self.custom)]})
        cast, evidence = resources.discover('Robot walks.')
        self.assertEqual(cast['libraries'], ['production/local-library', str(self.custom)])
        moved = self.root / 'relocated-library'
        with patch.object(resources, 'RESOURCES', moved):
            locations = resources.roots(cast['libraries'])
        self.assertEqual(locations['extra-1'], moved / 'production/local-library')
        self.assertEqual(locations['extra-2'], self.custom)
        self.assertFalse(evidence['issues'])

    def test_custom_metadata_and_changed_dependency(self):
        model = self.custom/'fixture.gltf'
        pixels = self.custom/'texture.bin'
        pixels.write_bytes(b'abc')
        model.write_text(json.dumps({'asset':{'version':'2.0'},'buffers':[{'uri':pixels.name}]}))
        light = {'Stone':{'surface':['Alpha Mix',2],'albedo':['Albedo','Color'],'weight':.42}}
        info = {'name':'Singing Stone','aliases':['поющий камень'],'kind':'prop','source':'Local author',
                'rights':'Commissioned for production','dependencies':{pixels.name:resources.file_hash(pixels)},
                'relight':light}
        resources.write(model.with_name(model.name+'.asset.json'),info)
        cast, evidence = resources.discover('Поющий камень в воде.',[self.custom])
        self.assertEqual(cast['selected'][0]['sha256'],resources.file_hash(model))
        self.assertEqual(cast['selected'][0]['root'],'extra-1')
        self.assertEqual(cast['selected'][0]['relight'],light)
        self.assertFalse(evidence['issues'])
        pixels.write_bytes(b'abd')
        cast,evidence=resources.discover('Поющий камень.',[self.custom])
        self.assertFalse(cast['selected'])
        self.assertIn('dependency differs',evidence['issues'][0])

    def test_unlicensed_files_remain_candidates_and_missing_files_do_not_block_others(self):
        # A valid header can be inspected before the artist supplies provenance.
        (self.custom/'treasure.gltf').write_text('{"asset":{"version":"2.0"}}')
        cast, evidence = resources.discover('Robot discovers treasure',[self.custom,self.root/'missing'])
        self.assertEqual([c['name'] for c in cast['selected']],['Robot Expressive'])
        self.assertIn('treasure',[c['name'] for c in evidence['candidates']])
        self.assertIn('Missing library',str(evidence['issues']))

    def test_external_gltf_cannot_escape_library(self):
        model = self.custom/'treasure.gltf'
        model.write_text('{"asset":{"version":"2.0"},"images":[{"uri":"../secret.jpg"}]}')
        resources.write(model.with_name(model.name+'.asset.json'),{'source':'owner','rights':'CC0'})
        cast,evidence = resources.discover('Treasure',[self.custom])
        self.assertFalse(cast['selected'])
        self.assertIn('outside library',str(evidence['issues']))

    def test_stage_retry_preserves_a_working_edit_and_concurrent_call_reuses_its_baseline(self):
        cast,_ = resources.discover('Robot walks.')
        project=self.root/'project.json'
        resources.write(project,{'prompt':'Robot walks.','production_resources':cast,'story':{'fps':24}})
        def produce(args,check):
            Path(args[-2]).write_bytes(b'baseline scene')
            resources.write(args[-1],{'assets':[]})
        with patch.object(resources.subprocess,'run',side_effect=produce) as render:
            with ThreadPoolExecutor(max_workers=2) as pool:
                results=list(pool.map(resources.stage,[project,project]))
            self.assertEqual(results[0],results[1])
            self.assertEqual(render.call_count,1)
            first=results[0]
            first.write_bytes(b'artist edit with custom lights')
            clean=resources.stage(project)
            self.assertNotEqual(first,clean)
            self.assertEqual(first.read_bytes(),b'artist edit with custom lights')
            updated=resources.read(project)['production_resources']
            self.assertEqual(updated['working_edit']['sha256'],resources.file_hash(first))
            receipt=self.root/updated['stage']['receipt']
            receipt.unlink()
            third=resources.stage(project)
            self.assertNotEqual(clean,third)
            self.assertEqual(clean.read_bytes(),b'baseline scene')
            self.assertEqual(third.read_bytes(),b'baseline scene')


if __name__=='__main__':
    unittest.main()

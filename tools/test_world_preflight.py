import json
from pathlib import Path
import struct
import subprocess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from PIL import Image
from tools.world_preflight import _audible_placement, _context_selectors, _dota_unit_index, _matches_source_transform, _site_witnesses, file_hash, inspect_gltf, select_assets, validate_project_assets, validate_screen_assets


class WorldPreflightTests(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)
        self.identity = 'dota:models/heroes/kunkka/kunkka.vmdl_c'
        self.asset = self.folder/'hero.glb'
        self.preview = self.folder/'proof.png'
        Image.new('RGB',(9,8),(26,94,86)).save(self.preview)
        self.texture = self.folder/'material.png'
        Image.new('RGB',(5,7),(120,80,55)).save(self.texture)
        self.original=self.folder/'kunkka.vmdl_c'
        self.original.write_bytes(b'original-fixture-only')
        self.glb(self.identity[5:])
        self.project={'prompt':'Kunkka in the studio', 'story':{'world':'studio',
                      'named_assets':[{'id':'hero','identity':self.identity,'kind':'character'}]}}
        self.record=dict(self.project['story']['named_assets'][0],source='fixture original resource',
                         version='fixture 1',rights='original test geometry',path=self.asset.name)
        self.project['assets']=[self.record]
        self.receipt()

    def glb(self, embedded_name, unused_node=None):
        xyz=struct.pack('<9f',0,0,0,1,0,0,0,1,0)
        doc={'asset':{'version':'2.0'},'scene':0,'scenes':[{'nodes':[0]}],
             'nodes':[{'name':embedded_name,'mesh':0}],
             'meshes':[{'primitives':[{'attributes':{'POSITION':0}}]}],
             'buffers':[{'byteLength':len(xyz)}],'bufferViews':[{'buffer':0,'byteLength':len(xyz)}],
             'accessors':[{'bufferView':0,'componentType':5126,'count':3,'type':'VEC3'}],
             'images':[{'uri':self.texture.name}]}
        if unused_node:
            doc['nodes'].append({'name':unused_node})
        chunk=json.dumps(doc).encode()
        chunk+=b' '*(-len(chunk)%4)
        self.asset.write_bytes(struct.pack('<4s4I',b'glTF',2,28+len(chunk)+len(xyz),len(chunk),0x4E4F534A)
                               +chunk+struct.pack('<II',len(xyz),0x004E4942)+xyz)

    def receipt(self):
        sha=file_hash(self.asset)
        self.record['sha256']=sha
        p=self.folder/'receipt.json'
        p.write_text(json.dumps(dict(identity=self.identity,asset_sha256=sha,source=self.record['source'],
            version=self.record['version'],status='imported',loader='fixture',observation='visible triangle',
            game_resource=self.identity[5:],original={'path':self.original.name,'sha256':file_hash(self.original)},
            dependencies={self.texture.name:file_hash(self.texture)},
            proof={'path':self.preview.name,'sha256':file_hash(self.preview)})),encoding='utf8')
        self.record['import_evidence']={'path':p.name,'sha256':file_hash(p)}

    def test_exact_import_and_texture_integrity(self):
        self.assertEqual(validate_project_assets(self.project,self.folder),[])
        Image.new('RGB',(5,7),(180,50,25)).save(self.texture)
        self.assertIn('texture/buffer', str(validate_project_assets(self.project,self.folder)))

    def test_renamed_other_game_model_rejected_despite_current_hashes(self):
        self.glb('models/heroes/axe/axe.vmdl_c', unused_node=self.identity[5:])
        self.receipt()
        self.assertIn('identity absent', str(validate_project_assets(self.project,self.folder)))

    def test_assembled_character_checks_materials_of_separate_costume(self):
        part_dir = self.folder/'costume'
        part_dir.mkdir()
        costume = part_dir/'coat.glb'
        costume.write_bytes(self.asset.read_bytes())
        texture = part_dir/self.texture.name
        texture.write_bytes(self.texture.read_bytes())
        path = self.folder/'receipt.json'
        receipt = json.loads(path.read_text('utf8'))
        receipt['components'] = [dict(path='costume/coat.glb',sha256=file_hash(costume),
                                      identity=self.identity,
                                      dependencies=inspect_gltf(costume,'character',self.identity)['dependencies'])]
        path.write_text(json.dumps(receipt),encoding='utf8')
        self.record['import_evidence']['sha256'] = file_hash(path)
        self.assertEqual(validate_project_assets(self.project,self.folder),[])
        Image.new('RGB',(5,7),(50,120,255)).save(texture)
        self.assertIn('component texture/buffer',str(validate_project_assets(self.project,self.folder)))

    def test_icon_and_stale_proof_rejected(self):
        self.record.update(path=self.texture.name,sha256=file_hash(self.texture))
        self.assertIn('representation',str(validate_project_assets(self.project,self.folder)))
        self.record.update(path=self.asset.name,sha256=file_hash(self.asset))
        Image.new('RGB',(9,8),(200,200,200)).save(self.preview)
        self.assertIn('changed file',str(validate_project_assets(self.project,self.folder)))

    def test_named_dota_mesh_cannot_hide_identity_in_an_uninspected_container(self):
        impostor=self.folder/'hero.blend'
        impostor.write_bytes(b'unrelated Blender file')
        self.record.update(path=impostor.name,sha256=file_hash(impostor))
        self.assertIn('identity verification',str(validate_project_assets(self.project,self.folder)))

    def test_named_dota_location_needs_source_placement(self):
        self.record['kind']='location'
        self.project['story']['named_assets'][0]['kind']='location'
        self.assertIn('lacks placement',str(validate_project_assets(self.project,self.folder)))

    def test_other_required_identity_cannot_be_replaced(self):
        self.project['story']['named_assets'][0]['identity']='fixture:antique-telescope'
        self.assertIn('differs',str(validate_project_assets(self.project,self.folder)))

    def test_correct_inventory_but_replaced_visible_object(self):
        def record(path):
            return {'path':path.name,'sha256':file_hash(path)}
        mask = self.folder/'mask.png'
        mask_image = Image.new('L',(32,32))
        mask_image.paste(255,(8,8,24,24))
        mask_image.save(mask)
        picture = self.folder/'frame.png'
        original = Image.new('RGB',(32,32))
        original.paste((230,125,30),(8,8,24,24))
        original.save(picture)
        use = dict(id='hero',identity=self.identity,asset_sha256=self.record['sha256'],
                   dependencies={self.texture.name:file_hash(self.texture)},
                   frames=[dict(frame=0,method='object_id',mask=record(mask),picture=record(picture))])
        for present in (True,False):
            with self.subTest(present=present):
                candidate = self.folder/'render.png'
                (original if present else Image.new('RGB',(32,32))).save(candidate)
                movie = self.folder/'render.mp4'
                subprocess.run(['ffmpeg','-nostdin','-loglevel','error','-y','-i',str(candidate),
                                '-frames:v','1','-pix_fmt','yuv420p',str(movie)],check=True)
                revision = {'source':file_hash(self.asset),'video':file_hash(movie)}
                report = self.folder/'placement.json'
                report.write_text(json.dumps({'revision':revision,'assets':[use]}),encoding='utf8')
                review = dict(artifacts=[dict(role='source',**record(self.asset)),
                                         dict(role='video',**record(movie))],
                              placement_evidence=record(report))
                self.assertEqual(validate_project_assets(self.project,self.folder),[])
                errors = validate_screen_assets(self.project,self.folder,review,revision)
                if present:
                    self.assertEqual(errors,[])
                else:
                    self.assertIn('witness pixels',str(errors))

    def test_omission_and_explicit_style_only(self):
        project={'prompt':'Пудж в потайной лавке Dota 2 берёт Divine Rapier.',
                 'story':{'world':'Dota 2','named_assets':[]}}
        errors=validate_project_assets(project,self.folder)
        self.assertTrue(all(any(s in e for e in errors) for s in ('Pudge','Rapier','Secret Shop')))
        project={'prompt':'Карнавал в стиле Dota 2. Не использовать Пуджа или его модель.',
                 'story':{'world':'оригинальный карнавал','named_assets':[]}}
        self.assertEqual(validate_project_assets(project,self.folder),[])

    def test_original_and_legacy_workflows(self):
        self.assertEqual(validate_project_assets({'prompt':'a lighthouse'},self.folder),[])
        self.assertEqual(validate_project_assets({'story':{'world':'a lighthouse','named_assets':[]}},self.folder),[])

    def test_invented_setting_cannot_erase_the_requested_dota_map(self):
        project={'prompt':'Pan across the Dota 2 map.',
                 'story':{'world':'an invented field','named_assets':[]}}
        self.assertIn('declared Dota world',str(validate_project_assets(project,self.folder)))

    def test_comic_freedom_does_not_authorize_the_other_shop_or_a_cosmetic_unit(self):
        project={'prompt':'У потайной лавки Radiant в Dota 2 Кункка танцует. Осадная повозка Dire отбивает такт.',
                 'story':{'world':'Dota 2','named_assets':[]}}
        choices = select_assets(project,self.folder)['matches']
        by_kind = {e['kind']:e['identities'] for e in choices}
        self.assertEqual(by_kind['location'],['dota:maps/dota/worldnodes/n0_lr0_agg_prop_secretshop_radiant001_0.vmdl_c'])
        self.assertIn('creep_bad_siege',by_kind['prop'][0])
        self.assertEqual(by_kind['character'],[self.identity])
        project['story']['named_assets'] = [
            dict(id='shop',kind='location',identity=by_kind['location'][0].replace('radiant','dire')),
            dict(id='cart',kind='prop',identity='dota:models/creeps/creep_2021_dire_siege.vmdl_c')]
        errors = validate_project_assets(project,self.folder)
        self.assertTrue(all(any(name in e for e in errors) for name in ('Radiant Secret Shop','Dire Siege Creep','Kunkka')))

    def test_valid_matrix_taken_from_neighbour_cannot_relocate_a_shop(self):
        import numpy as np
        native = 'm_fragmentTransforms = [[1,0,0,3,0,1,0,2,0,0,1,8]] m_renderableModel = resource:"map/other.vmdl" } '
        native += 'm_fragmentTransforms = [[1,0,0,6,0,1,0,2,0,0,1,8]] m_renderableModel = resource:"map/shop.vmdl"'
        good = np.array([[1,0,0,6],[0,1,0,2],[0,0,1,8]])
        self.assertTrue(_matches_source_transform(native,'map/shop.vmdl_c',good))
        bad=good.copy()
        bad[0,3]=3
        self.assertFalse(_matches_source_transform(native,'map/shop.vmdl_c',bad))

    def test_separate_map_actor_must_be_opened_placed_in_the_shared_units_and_seen(self):
        import copy
        ent=self.folder/'site.vents_c';ent.write_bytes(b'mock compiled entity lump')
        native='====0====\nclassname "merchant"\nmodel resource_name:"models/vendor.vmdl"\norigin [1,2,3]\nangles [0,0,0]\nscales [1,1,1]'
        selectors=[{'group':'vendor','classname':'merchant','radius_xy_units':50,'must_be_seen':True}]
        model='models/vendor.vmdl_c'
        receipt={'map_site':{'entity_lump':'maps/test/site.vents_c','node':'maps/test/node.vwnod_c',
                 'node_evidence':{'path':ent.name,'sha256':file_hash(ent)},'source_instance_3x4':[[1,0,0,1],[0,1,0,2],[0,0,1,3]]},
                 'components':[{'identity':'dota:'+model}]}
        instance=dict(group='vendor',model=model,origin=[1,2,3],angles=[0,0,0],scales=[1,1,1],
                      scene_matrix_3x4=[[1,0,0,0],[0,1,0,0],[0,0,1,0]],
                      film_matrix_3x4=[[.5,0,0,0],[0,.5,0,0],[0,0,.5,0]])
        witness={'without':{'path':'without.png'}}
        use={'site_context':{'instances':[instance],'entity_lump':{'path':ent.name,'sha256':file_hash(ent)},
             'witnesses':{'vendor':[witness]},'world_mapping':{'scale':.5,'anchor':[0,0,0],'actor_scales':{'dota:hero':.4}}}}
        selection={'matches':[{'quote':'hero','unit_definitions':{'unit':{'model':'dota:hero','scale':.8}}}]}
        with patch('tools.world_preflight._entity_text',return_value=native), patch('tools.world_preflight._verify_pack_member'):
            self.assertEqual(_site_witnesses(self.folder,use,receipt,selectors,selection),[witness])
            for key in ('missing','wrongUnits','invisible'):
                bad=copy.deepcopy(use)
                if key=='missing':bad['site_context']['instances']=[]
                if key=='wrongUnits':bad['site_context']['world_mapping']['scale']=1
                if key=='invisible':bad['site_context']['witnesses'].clear()
                with self.subTest(key=key), self.assertRaises(ValueError):
                    _site_witnesses(self.folder,bad,receipt,selectors,selection)
        selectors[0]['aliases']=['торгов*']
        omission={'identity':'map:test','group':'vendor','quote':'без торговца'}
        project={'prompt':'Комедия у лавки без торговца.','story':{'site_omissions':[omission]}}
        self.assertEqual(_context_selectors(project,'map:test',selectors),[])
        omission['quote']='Комедия'
        with self.assertRaisesRegex(ValueError,'explicit requested departure'):
            _context_selectors(project,'map:test',selectors)

    def test_other_world_catalog_binds_the_quoted_name_to_imported_original_bytes(self):
        identity = 'harbors:atlas/observatory'
        entry = {'name':'East Observatory','aliases':['East Observatory'],'kind':'location',
                 'identities':[identity], 'original_sha256':{identity:file_hash(self.original)},
                 'prepared_sha256':{identity:file_hash(self.asset)}}
        index=self.folder/'catalog.json'
        index.write_text(json.dumps({'world':'harbors','aliases':['Nine Harbors'],'entries':[entry]}),encoding='utf8')
        project=self.project
        project['prompt']='In Nine Harbors, the East Observatory walks on stilts.'
        project['story'].update(resource_catalogs=[{'path':index.name,'sha256':file_hash(index)}],
                                resource_mentions=[{'quote':'East Observatory','kind':'location'}])
        self.identity=identity
        required=project['story']['named_assets'][0]
        required.update(identity=identity,kind='location')
        self.record.update(required)
        self.receipt()
        self.assertEqual(validate_project_assets(project,self.folder),[])
        self.glb('different building')
        self.receipt()
        self.assertIn('prepared asset differs',str(validate_project_assets(project,self.folder)))
        self.original.write_bytes(b'new substitute with fresh intake receipt')
        self.receipt()
        self.assertIn('original bytes differ',str(validate_project_assets(project,self.folder)))
        project['prompt']+=' A brass comet sounds.'
        project['story']['resource_mentions'].append({'quote':'brass comet','kind':'sound'})
        self.assertIn('unresolved resource mention: brass comet',str(validate_project_assets(project,self.folder)))
        index.write_text('{}',encoding='utf8')
        self.assertIn('changed file: catalog.json',str(validate_project_assets(project,self.folder)))

    def test_sound_is_identified_from_decoded_mix_and_missing_sound_fails(self):
        import numpy as np
        import wave
        ts=np.arange(6400)/16000.
        def tone(filename,signal):
            with wave.open(str(filename),'wb') as f:
                f.setparams((1,2,16000,0,'NONE',''))
                f.writeframes(np.rint(signal*16000).astype('<i2').tobytes())
        source=self.folder/'signal.wav'
        mix=self.folder/'mix.wav'
        guide=np.sin(2*np.pi*(300*ts+100*ts**2))
        bed=np.sin(2*np.pi*450*ts)
        tone(source,guide)
        use={'audio_window':{'source_start_s':.04,'movie_start_s':.04,'duration_s':.28}}
        tone(mix,.45*guide+.1*bed)
        _audible_placement(source,mix,use)
        tone(mix,.1*bed)
        with self.assertRaisesRegex(ValueError,'absent or indistinct'):
            _audible_placement(source,mix,use)

    def test_installed_unit_binding_and_localization_add_a_new_name_and_sound(self):
        units = '"DOTAUnits"\n{\n\t"npc_dota_test_pilot"\n\t{\n\t\t"Model" "models/test/stock.vmdl"\n'
        units += '\t\t"ModelScale" "0.75"\n\t\t"SoundSet" "Test_Pilot"\n\t}\n}'
        event = '\tTest_Pilot.Move =\n\t{\n\t\tvsnd_files = "sounds/test/footstep.vsnd"\n\t}'
        def extract(command,**kwargs):
            root=Path(command[command.index('-o')+1])
            files={'soundevents/game_sounds_creeps.vsndevts':event} if '-d' in command else {
                'scripts/npc/npc_units.txt':units,
                'resource/localization/abilities_russian.txt':'"npc_dota_test_pilot" "Смотритель маяка"',
                'resource/localization/abilities_english.txt':'"npc_dota_test_pilot" "Beacon Keeper"'}
            for name,txt in files.items():
                f=root/name
                f.parent.mkdir(parents=True,exist_ok=True)
                f.write_text(txt,encoding='utf8')
        dest=self.folder/'dota-content/asset-index.json'
        with patch('tools.world_preflight.subprocess.run',side_effect=extract), patch('tools.world_preflight.RESOURCES',self.folder):
            self.assertEqual(_dota_unit_index(dest),1)
            result=select_assets({'prompt':'В Dota 2 Смотритель маяка зевает.'},self.folder)
        row, = result['matches']
        self.assertEqual(row['identities'],['dota:models/test/stock.vmdl_c'])
        original=row['unit_definitions']['npc_dota_test_pilot']
        self.assertEqual(original['scale'],.75)
        self.assertEqual(original['sound_events']['Move'],['sounds/test/footstep.vsnd_c'])
        self.assertTrue(select_assets({'prompt':'Visit the harbor.', 'story':{'game_world':'unsigned'}},self.folder)['unresolved'])

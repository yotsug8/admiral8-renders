"""Print a compact, live source index; no model, network or dependencies required."""
import argparse
import ast
import json
import os
from pathlib import Path
import subprocess
import sys
if __package__:
    from .workspace_hygiene import LOCAL_AREAS, LOCAL_ASSET_DIRS, directory_link
else:
    from workspace_hygiene import LOCAL_AREAS, LOCAL_ASSET_DIRS, directory_link

ROOT = Path(__file__).resolve().parents[1]
AREAS = {
    'branding': ['tools/creator_brand.py', 'assets/creator/brand.json',
                 'assets/creator/wordmark.png', 'assets/creator/wordmark.provenance.json'],
    'render': ['tools/blender/run_render_job.py', 'tools/blender/render_study_frames.py', 'tools/blender/export_render_job.py',
               'tools/blender/assemble_shots.py', 'tools/render_storage.py', 'tools/media_color.py'],
    'scene': ['tools/production_resources.py', 'tools/scene_request_3d.py', 'tools/scene_revision.py',
              'tools/blender/scene_plan.py', 'tools/blender/contact_metrics.py',
              'tools/blender/motion_metrics.py'],
    'dota': ['tools/dota_engine/project.py', 'tools/dota_engine/hero_parts.py',
             'tools/blender/dota_map.py', 'tools/blender/render_scene.py'],
    'audio': ['tools/sound_edit.py', 'tools/skit/mix.py', 'tools/skit/voices.py', 'tools/skit/character_voice.py',
              'tools/dialogue_request.py'],
    '2d': ['video.py', 'video.html', 'scene.js', 'scene_resources.js', 'scene_lottie.js'],
    'setup': ['requirements.txt', 'tools/paths.py', 'tools/resource_paths.py', 'tools/quickstart.py',
              'tools/project_workspace.py', 'tools/optional_addons.py'],
    'qa': ['tools/check.py', 'tools/check_pipeline.py', 'tools/reference_review.py',
           'tools/review_gate.py', 'tools/story_review.py', 'tools/world_preflight.py',
           'tools/prop_transfer.py', 'tools/scene_obstacles.py', 'tools/screen_motion.py',
           'tools/lookdev_surfaces.py', 'tools/mesh_motion_audit.py', 'tools/workspace_hygiene.py',
           'examples/quality_regressions.json'],
}


def tracked_files():
    try:
        top = subprocess.check_output(['git', 'rev-parse', '--show-toplevel'], cwd=ROOT,
                                      stderr=subprocess.DEVNULL, text=True).strip()
        if Path(top).resolve() == ROOT.resolve():
            result = subprocess.check_output(['git', 'ls-files', '-z'], cwd=ROOT)
            return sorted(p for p in result.decode('utf-8').split('\0') if p and (ROOT / p).is_file())
    except (OSError, subprocess.CalledProcessError):
        pass
    # A clean release archive has no .git; do not traverse local production data.
    excluded = {*LOCAL_AREAS, 'node_modules', '__pycache__', 'venv', 'env'}
    files = []
    for folder, directories, names in os.walk(ROOT):
        base = Path(folder)
        omitted = excluded | LOCAL_ASSET_DIRS if base == ROOT / 'assets' else excluded
        directories[:] = [name for name in directories if not name.startswith('.') and name not in omitted
                          and not directory_link(base / name)]
        files.extend((Path(folder) / name).relative_to(ROOT).as_posix() for name in names
                     if not name.startswith('.') and not name.endswith(('.pyc', '.log')))
    return sorted(files)


def describe(path):
    file = ROOT / path
    print(path)
    if file.suffix != '.py':
        return
    tree = ast.parse(file.read_text(encoding='utf-8-sig'), filename=path)
    for node in tree.body:
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            print('  ' + ast.unparse(node))
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            print(f'  {node.lineno}: {node.name}({ast.unparse(node.args)})')
        elif isinstance(node, ast.ClassDef):
            print(f'  {node.lineno}: class {node.name}')

def recovery_state(root):
    """Show the production entry point, local work and optional regression catalog."""
    root = Path(root).resolve()
    state = {'guide': 'PROJECT_GUIDE.md', 'production': {'version': '1.0',
             'start': 'tools/project_workspace.py', 'workflow': 'PROJECT_GUIDE.md#production-10'},
             'trial_catalog': 'examples/quality_regressions.json', 'active_project': None}
    if (root / '.git').exists():
        def git(*args):
            return subprocess.check_output(['git', *args], cwd=root).decode('utf-8').rstrip('\r\n')
        state['git'] = {'head': git('rev-parse', 'HEAD'),
                        'status': git('-c', 'core.quotepath=false', 'status', '--short', '--branch').splitlines()}
    else:
        state['git'] = None
    workspace = root / 'out/workspace.json'
    if not workspace.is_file():
        state['mode'] = 'clean_checkout'
        return state
    local = json.loads(workspace.read_text(encoding='utf-8-sig'))
    state['mode'] = 'local_workspace'
    state['last_closed_project'] = local.get('last_closed_project')
    pointer = local['active_project']
    if pointer is not None:
        if not isinstance(pointer, str) or not pointer or Path(pointer).is_absolute():
            raise ValueError('Expected a relative project.json path in out/workspace.json')
        project = (workspace.parent / pointer).resolve()
        if project.name != 'project.json' or not project.is_relative_to(workspace.parent):
            raise ValueError('Active project must be a project.json inside out/')
        data = json.loads(project.read_text(encoding='utf-8-sig'))
        state['active_project'] = {'file': project.relative_to(root).as_posix(), 'id': data['id'],
                                   'status': data['status'], 'next_step': data['next_step']}
        if data['status']=='ready_for_user_review':
            if not __package__:
                sys.path.insert(0,str(ROOT))
            from tools.review_gate import validate
            errors = validate(project, stage='final', require_contract=True)
            if errors:
                state['active_project'].update(status='review_blocked',next_step=errors[0])
    return state


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--area', choices=AREAS)
    parser.add_argument('--find', help='Case-insensitive fragment of a tracked path')
    parser.add_argument('--symbols', action='store_true', help='Top-level Python signatures and imports')
    parser.add_argument('--check', action='store_true', help='Fail if an indexed entry is missing')
    parser.add_argument('--state', action='store_true', help='Show live Git, production entry point and current work')
    args = parser.parse_args()
    if args.state:
        if args.area or args.find or args.symbols or args.check:
            parser.error('--state is a separate lookup')
        try:
            if not sys.stdout.isatty():
                sys.stdout.reconfigure(encoding='utf-8')
            print(json.dumps(recovery_state(ROOT), indent=2, ensure_ascii=False))
        except (OSError, ValueError, KeyError, subprocess.CalledProcessError) as exc:
            parser.error(f'Cannot restore project state: {exc}')
        return
    missing = [p for group in AREAS.values() for p in group if not (ROOT / p).is_file()]
    if missing:
        parser.error('Missing indexed files: ' + ', '.join(missing))
    if args.check:
        print(f'Index OK: {sum(map(len, AREAS.values()))} entry points')
        return
    if args.find:
        files = [p for p in tracked_files() if args.find.casefold() in p.casefold()]
    elif args.area:
        files = AREAS[args.area]
    else:
        for area, paths in AREAS.items():
            print(area + ': ' + ', '.join(paths))
        print('Rules/state/lessons: PROJECT_GUIDE.md; local assets: cache/resources/, _game/; work: out/, qa/')
        return
    for path in files:
        describe(path) if args.symbols else print(path)


if __name__ == '__main__':
    main()

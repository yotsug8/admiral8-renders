"""Create a clean production workspace from a prompt; this does not generate a video."""
import argparse
import json
from pathlib import Path
import re
import subprocess

try:
    from .reference_review import select_references
    from .resource_paths import RESOURCES
    from .production_resources import discover, stage
    from .review_gate import initial_requirements
    from .story_review import direction_errors, initial_story
    from .world_preflight import select_assets
except ImportError:  # Direct CLI invocation.
    from reference_review import select_references
    from resource_paths import RESOURCES
    from production_resources import discover, stage
    from review_gate import initial_requirements
    from story_review import direction_errors, initial_story
    from world_preflight import select_assets


ROOT = Path(__file__).resolve().parents[1]


def create(parent, name, prompt, *, direction=None, libraries=()):
    if not re.fullmatch(r'[a-z0-9][a-z0-9_-]{0,63}', name):
        raise ValueError('Project name must use lowercase letters, digits, _ or -')
    if not prompt.strip():
        raise ValueError('A nonempty prompt is required')
    story = initial_story()
    if direction is not None:
        allowed = {'form', 'subject', 'intent', 'freedom', 'audio'}
        if not isinstance(direction, dict) or set(direction) - allowed:
            raise ValueError('Direction must be an object with form, subject, intent, audio and optional freedom')
        errors = direction_errors(direction)
        if errors:
            raise ValueError('; '.join(errors))
        story.update(direction)
    catalog = RESOURCES / 'references' / 'catalog.json'
    ref_selection = None
    if catalog.is_file():
        try:
            ref_selection = select_references(catalog, prompt)
        except (OSError, ValueError) as exc:
            ref_selection = {'matches': [], 'catalog_issue': str(exc)}

    search_text = '\n'.join([prompt, *(str(story.get(key) or '') for key in ('subject','world','intent'))])
    resources, candidates = discover(search_text, libraries)

    parent = Path(parent).resolve()
    folder = parent / name
    folder.mkdir(parents=True, exist_ok=False)
    for child in ('source', 'scenes', 'audio', 'renders', 'qa'):
        (folder / child).mkdir()
    data = {
        'schema_version': 2, 'id': name, 'prompt': prompt.strip(), 'status': 'planning',
        'story': story,
        'brief': {}, 'shots': [], 'assets': [], 'decisions': [], 'feedback': [],
        'production_resources': resources,
        'finish': {'picture': [], 'colour': None, 'sound': 'source', 'signature': True, 'output': 'renders/master.mp4'},
        'checks': [], 'deliverables': [], 'next_step': 'Read PROJECT_GUIDE.md and prepare the brief',
        'requirements': initial_requirements(),
        'review': {'guide_sha256': None, 'reviewed_at': None, 'coverage_note': '',
                   'artifacts': [], 'observations': {}, 'defects': []},
    }
    if ref_selection is not None:
        path = folder / 'qa' / 'reference-selection.json'
        path.write_text(json.dumps(ref_selection, ensure_ascii=False, indent=2), encoding='utf8')
        data['decisions'].append({'reference_candidates': 'qa/reference-selection.json'})
    world = select_assets(data,folder)
    if world['worlds'] or world['unresolved']:
        (folder/'qa/world-selection.json').write_text(json.dumps(world,ensure_ascii=False,indent=2),encoding='utf8')
        data['decisions'].append({'named_world_candidates':'qa/world-selection.json'})
    (folder/'qa/resource-candidates.json').write_text(json.dumps(candidates,ensure_ascii=False,indent=2),encoding='utf8')
    (folder / 'project.json').write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding='utf-8')
    return folder


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('name')
    parser.add_argument('--prompt', required=True)
    parser.add_argument('--parent', type=Path, default=ROOT / 'out')
    parser.add_argument('--direction', type=Path,
                        help='Optional JSON artistic brief: form, subject, intent, audio and optional freedom')
    parser.add_argument('--asset-library',action='append',type=Path,default=[],
                        help='Include local creative assets and their <file>.asset.json metadata (repeatable)')
    parser.add_argument('--stage-resources',action='store_true',help='Build the selected editable resource scene now')
    args = parser.parse_args()
    try:
        direction = json.loads(args.direction.read_text(encoding='utf-8-sig')) if args.direction else None
        folder = create(args.parent, args.name, args.prompt, direction=direction, libraries=args.asset_library)
        print(folder,flush=True)
        if args.stage_resources:
            print(stage(folder/'project.json'))
    except (ValueError, OSError, RuntimeError, subprocess.CalledProcessError) as exc:
        parser.error(str(exc))


if __name__ == '__main__':
    main()

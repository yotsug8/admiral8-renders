"""Create sampled visual evidence or a full technical decode report; no artistic approval."""
import argparse
import hashlib
import io
import json
import math
from pathlib import Path
import re
import subprocess
import shutil
from fractions import Fraction
from tempfile import TemporaryDirectory

def _terms(value):
    if isinstance(value, str):
        return [value] if value.strip() else []
    if isinstance(value, list):
        return [item for item in value if isinstance(item, str) and item.strip()]
    return []


def _words(text):
    return ' '.join(re.findall(r'[^\W_]+', text.casefold().replace('ё', 'е')))


def _mentions(text, phrase):
    return bool(phrase and f' {phrase} ' in f' {text} ')


def _catalog_notes(path):
    """Read only observations explicitly keyed to an ID in the local review notes."""
    notes = {}
    if path.is_file():
        for line in path.read_text('utf-8-sig').splitlines():
            table = re.match(r'^\|\s*([\w.-]+)[,:\s][^|]*\|\s*([^|]+)\|', line)
            bullet = re.match(r'^-\s+\*\*([\w.-]+),.*?\*\*\s+(.+)', line)
            item = table or bullet
            if item:
                notes.setdefault(item[1].casefold(), []).append(item[2].strip())
    return notes


def select_references(catalog, prompt, *, aspects=(), exclude=(), include=()):
    """Retrieve available material by ID, catalog tags or explicit search phrases.

    The caller can supply alternative-language terms in aspects and user exclusions
    in exclude. Returned observations are suggestions for viewing the source.
    """
    catalog = Path(catalog)
    data = json.loads(catalog.read_text('utf-8-sig'))
    entries = data.get('entries') if isinstance(data, dict) else data
    if not isinstance(entries, list) or any(not isinstance(e, dict) or not e.get('id') for e in entries):
        raise ValueError('Reference catalog must contain entries with IDs')
    notes_file = catalog.with_name('review-notes.md')
    notes = _catalog_notes(notes_file)
    requested = {key.casefold(): key for key in include}
    blocked = {_words(term) for term in exclude}
    # Catch simple negated IDs/tags in raw briefs. More complex or translated
    # constraints belong in the agent's explicit per-request reference query.
    negation = re.compile(r'\b(?:без|исключая|не использовать|without|exclude|avoid|no)\s+([^.;,!?\n]+)', re.I)
    negative_text = ' '.join(_words(m[1]) for m in negation.finditer(prompt))
    raw = _words(negation.sub(' ', prompt))
    aspects = [(term, _words(term)) for term in aspects if _words(term)]
    words = raw.split()
    phrases = [' '.join(pair) for pair in zip(words, words[1:]) if all(len(w) >= 4 for w in pair)]
    result, missing, unindexed = [], dict(requested), []
    for entry in entries:
        key = str(entry['id'])
        ident = key.casefold()
        normalized_id = _words(key)
        explicit = ident in requested or (any(c.isdigit() for c in key) and _mentions(raw, normalized_id))
        if explicit:
            missing[ident] = key
        tags = [term for field in ('tags', 'aspects', 'genre', 'style') for term in _terms(entry.get(field))]
        descriptions = [term for field in ('title', 'description', 'observation', 'observations')
                        for term in _terms(entry.get(field))]
        observations = notes.get(ident, [])
        lines = [(v, _words(v)) for v in [*tags, *descriptions, *observations]]
        if not lines and entry.get('available', True):
            unindexed.append(key)
        if normalized_id in blocked or _mentions(negative_text, normalized_id):
            continue
        if any(_mentions(line, term) for term in blocked for _, line in lines):
            continue
        if any(_mentions(negative_text, _words(tag)) for tag in tags):
            continue
        matched = {term for term, norm in aspects if any(_mentions(line, norm) for _, line in lines)}
        if not aspects:
            matched.update(tag for tag in tags if _mentions(raw, _words(tag)))
            matched.update(phrase for phrase in phrases if any(_mentions(line, phrase) for _, line in lines))
        if not explicit and not matched:
            continue
        options = []
        if entry.get('available', True) and entry.get('path'):
            options.append(('original', entry))
        if (entry.get('review_proxy') or {}).get('path'):
            options.append(('review_proxy', entry['review_proxy']))
        for kind, media in options:
            path = catalog.parent / media['path']
            if not path.is_file():
                continue
            with path.open('rb') as f:
                digest = hashlib.file_digest(f, 'sha256').hexdigest()
            if media.get('sha256') and digest != media['sha256'].lower():
                continue
            matched_words = [_words(term) for term in matched]
            basis = [original for original, normalized in lines
                     if any(_mentions(normalized, term) for term in matched_words)]
            portable_path = Path(media['path'])
            if portable_path.is_absolute():
                portable_path = Path(portable_path.name)
            result.append({'id': key, 'path': portable_path.as_posix(), 'sha256': digest, 'source': kind,
                           'format': path.suffix.lower().lstrip('.'), 'explicit': explicit,
                           'matched': sorted(matched), 'basis': list(dict.fromkeys(basis)),
                           'limitations': _terms(entry.get('limitations'))})
            missing.pop(ident, None)
            break
    result.sort(key=lambda row: (not row['explicit'], -len(row['matched']), row['id'].casefold()))
    return {'matches': result, 'unresolved_ids': sorted(missing.values(), key=str.casefold),
            'unindexed_ids': unindexed, 'catalog_sha256': hashlib.sha256(catalog.read_bytes()).hexdigest()}


def technical_review(source, label, out):
    """Decode first video/audio streams fully; report clues, not artistic approval."""
    source = Path(source).resolve(strict=True)
    if not re.fullmatch(r'[A-Za-z0-9_-]{1,48}', label):
        raise ValueError('Use a neutral ID: letters, digits, underscore or hyphen')
    info = json.loads(subprocess.check_output([
        'ffprobe', '-v', 'error', '-show_streams', '-show_format',
        '-of', 'json', str(source)]))
    video = next((s for s in info['streams'] if s['codec_type'] == 'video'), None)
    if video is None:
        raise ValueError('No video stream')
    has_audio = any(s['codec_type'] == 'audio' for s in info['streams'])
    out = Path(out)
    out.mkdir(parents=True, exist_ok=False)
    with source.open('rb') as handle:
        digest = hashlib.file_digest(handle, 'sha256').hexdigest()
    command = ['ffmpeg', '-nostdin', '-hide_banner', '-v', 'info', '-xerror',
               '-i', str(source), '-map', '0:v:0', '-vf',
               'blackdetect=d=0.1:pix_th=0.10:pic_th=0.98,freezedetect=n=-50dB:d=0.2',
               '-fps_mode', 'passthrough']
    if has_audio:
        command += ['-map', '0:a:0', '-af', 'loudnorm=print_format=json']
    command += ['-progress', 'pipe:1', '-nostats', '-f', 'null', '-']
    run = subprocess.run(command, capture_output=True, text=True,
                         encoding='utf-8', errors='replace')
    (out / 'decode.log').write_text(run.stderr, encoding='utf-8')
    (out / 'progress.log').write_text(run.stdout, encoding='utf-8')
    black = [dict(zip(('start_s', 'end_s', 'duration_s'), map(float, row)))
             for row in re.findall(r'black_start:([\d.]+) black_end:([\d.]+) '
                                   r'black_duration:([\d.]+)', run.stderr)]
    freezes = []
    for kind, value in re.findall(r'lavfi\.freezedetect\.freeze_(start|end): ([\d.]+)', run.stderr):
        if kind == 'start':
            freezes.append({'start_s': float(value), 'end_s': None})
        elif freezes and freezes[-1]['end_s'] is None:
            freezes[-1]['end_s'] = float(value)
    audio = {'status': 'absent'}
    if has_audio:
        blocks = re.findall(r'\{\s*"input_i".*?\}', run.stderr, re.S)
        audio = {'status': 'not_measured'}
        if blocks:
            metrics = json.loads(blocks[-1])
            # Preserve '-inf' as a string (valid JSON and meaningful for silence).
            audio = {'status': 'measured', 'integrated_lufs': metrics['input_i'],
                     'true_peak_dbtp': metrics['input_tp'], 'range_lu': metrics['input_lra']}
    counts = re.findall(r'^frame=(\d+)$', run.stdout, re.M)
    decoded_frames = int(counts[-1]) if counts else None
    # Demuxers can report a truncated file as a warning and still exit 0.
    # progress=end means the process ended, not that all declared media survived.
    integrity_messages = [line for line in run.stderr.splitlines() if re.search(
        r'File ended prematurely|partial file|Packet corrupt|corrupt decoded frame|'
        r'Error while decoding|Error submitting packet|Invalid data found when processing input',
        line, re.I)]
    declared_frames = video.get('nb_frames', '')
    declared_frames = int(declared_frames) if str(declared_frames).isdigit() else None
    count_mismatch = (declared_frames is not None and declared_frames > 0
                      and decoded_frames != declared_frames)
    complete = (run.returncode == 0 and 'progress=end' in run.stdout
                and decoded_frames is not None and decoded_frames > 0
                and not integrity_messages and not count_mismatch)
    # Output progress covers the mapped streams together. Different stream tails,
    # timestamps and container metadata can explain a mismatch; do not diagnose
    # a render defect or fail solely from this approximate duration comparison.
    ends = re.findall(r'^out_time_us=(-?\d+)$', run.stdout, re.M)
    output_end = int(ends[-1]) / 1_000_000 if ends else None
    try:
        container_duration = float(info['format']['duration'])
        if not math.isfinite(container_duration) or container_duration <= 0:
            container_duration = None
    except (KeyError, ValueError, TypeError):
        container_duration = None
    duration_delta = (output_end - container_duration
                      if output_end is not None and container_duration is not None else None)
    report = {
        'id': label, 'source_sha256': digest, 'streams': info['streams'],
        'ffmpeg_version': subprocess.check_output(['ffmpeg', '-version'], text=True).splitlines()[0],
        'command': command, 'decode': 'completed' if complete else 'failed',
        'exit_code': run.returncode, 'decoded_video_frames': decoded_frames,
        'integrity_messages': integrity_messages,
        'declared_video_frames': declared_frames, 'frame_count_mismatch': count_mismatch,
        'duration_observation': {
            'declared_container_s': container_duration, 'decoded_output_end_s': output_end,
            'delta_s': duration_delta,
            'review_candidate': duration_delta is not None and abs(duration_delta) > .1,
            'interpretation': 'Diagnostic only; combined output progress is not per-stream duration '
                              'and metadata disagreement alone does not establish a render defect.'},
        'black_intervals': black, 'freeze_intervals': freezes, 'audio_metrics': audio,
        'playback_review': 'not performed', 'audio_review': 'not performed',
        'artistic_review': 'pending',
        'limits': 'First video and first audio stream only. Black/freeze detections are '
                  'review candidates, not defects: intentional pauses and fades also trigger. '
                  'An open freeze interval continues to the decoded end. No pose/contact, '
                  'sound identity, audio synchronization or artistic quality assessment. '
                  'Loudnorm output is discarded; input media is never changed.'}
    with source.open('rb') as handle:
        if hashlib.file_digest(handle, 'sha256').hexdigest() != digest:
            report['decode'] = 'invalidated_source_changed'
    (out / 'evidence.json').write_text(json.dumps(report, indent=2), encoding='utf-8')
    return report


def sample_times(duration, count, explicit=None):
    if not math.isfinite(duration) or duration <= 0:
        raise ValueError('Video duration must be positive and finite')
    if not 2 <= count <= 24:
        raise ValueError('Sample count must be between 2 and 24')
    # Include the closing beat without seeking into an audio-only container tail.
    last = duration - min(.1, duration / 2)
    times = explicit if explicit is not None else [
        last * i / (count - 1) for i in range(count)]
    if not times or len(times) > 24 or any(
            not math.isfinite(t) or t < 0 or t >= duration for t in times):
        raise ValueError('Use 1-24 finite timestamps within the video duration')
    return sorted(set(times))


def review(source, label, out, count=12, times=None):
    from PIL import Image, ImageDraw, ImageOps
    source = Path(source).resolve(strict=True)
    if not re.fullmatch(r'[A-Za-z0-9_-]{1,48}', label):
        raise ValueError('Use a neutral ID: letters, digits, underscore or hyphen')
    info = json.loads(subprocess.check_output([
        'ffprobe', '-v', 'error', '-show_streams', '-show_format',
        '-of', 'json', str(source)]))
    video = next((s for s in info['streams'] if s['codec_type'] == 'video'), None)
    if video is None:
        raise ValueError('No video stream')
    duration = float(video.get('duration') or info['format']['duration'])
    timestamps = sample_times(duration, count, times)
    out = Path(out)
    out.mkdir(parents=True, exist_ok=False)
    width, height, header = 240, 426, 24
    columns = min(4, len(timestamps))
    sheet = Image.new('RGB', (columns * width,
                     math.ceil(len(timestamps) / columns) * (height + header)), '#171717')
    samples = []
    for index, second in enumerate(timestamps):
        raw = subprocess.check_output([
            'ffmpeg', '-nostdin', '-v', 'error', '-ss', str(second), '-i', str(source),
            '-map', '0:v:0', '-frames:v', '1', '-f', 'image2pipe', '-c:v', 'png', '-'])
        with Image.open(io.BytesIO(raw)) as image:
            image.load()
            frame = image.convert('RGB')
        name = f'{label}-{index:02d}.png'
        frame.save(out / name)
        thumb = ImageOps.contain(frame, (width, height))
        x, y = index % columns * width, index // columns * (height + header)
        sheet.paste(thumb, (x + (width-thumb.width)//2, y+header+(height-thumb.height)//2))
        ImageDraw.Draw(sheet).text((x+5, y+5), f'{label}  {second:.3f}s', fill='white')
        samples.append({'requested_seconds': second, 'file': name})
    sheet.save(out / 'sheet.jpg', quality=92)
    with source.open('rb') as handle:
        digest = hashlib.file_digest(handle, 'sha256').hexdigest()
    report = {
        'id': label, 'source_sha256': digest, 'duration': duration,
        'size': [video['width'], video['height']], 'fps': video['avg_frame_rate'],
        'has_audio': any(s['codec_type'] == 'audio' for s in info['streams']),
        'samples': samples, 'playback_review': 'not performed by this tool',
        'audio_review': 'not performed', 'artistic_review': 'pending',
        'limits': 'Discrete frames only; timestamps are requested seek positions. '
                  'Labels do not anonymize embedded watermarks or metadata.'}
    (out / 'evidence.json').write_text(json.dumps(report, indent=2), encoding='utf-8')
    return report


def _decoded_frames(path):
    rows = subprocess.check_output([
        'ffmpeg', '-nostdin', '-v', 'error', '-xerror', '-copyts', '-i', str(path),
        '-map', '0:v:0', '-fps_mode', 'passthrough', '-enc_time_base', 'demux',
        '-f', 'framehash', '-hash', 'sha256', '-'], text=True)
    clock = next((line.split(':', 1)[1].strip() for line in rows.splitlines()
                  if line.startswith('#tb 0:')), None)
    if clock is None:
        raise ValueError('Missing decoded video time base')
    time_base = Fraction(clock)
    frames = []
    for row in rows.splitlines():
        if row and not row.startswith('#'):
            _, _, pts, duration, size, digest = (field.strip() for field in row.split(','))
            frames.append((int(pts) * time_base, int(duration) * time_base, int(size), digest))
    if not frames:
        raise ValueError('No decoded video frames for blind review')
    return frames


def blind_packet(source, label, out, project):
    """Freeze a cut and provide only a neutral silent copy and chronological images to a viewer."""
    source = Path(source).resolve(strict=True)
    out = Path(out).resolve()
    if not re.fullmatch(r'[0-9]{3,12}', label):
        raise ValueError('Use an opaque decimal ID for a blind cut')
    if out.exists():
        raise FileExistsError(f'Existing screening packet: {out}')
    prompt = json.loads(Path(project).read_text(encoding='utf-8-sig')).get('prompt')
    if not isinstance(prompt, str) or not prompt.strip():
        raise ValueError('Lock the original creative request before screening')
    out.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=out.parent) as temp:
        packet = Path(temp) / 'packet'
        view = packet / 'view'
        view.mkdir(parents=True)
        original = packet / ('original' + source.suffix)
        shutil.copyfile(source, original)
        def file_hash(path):
            with path.open('rb') as f:
                return hashlib.file_digest(f, 'sha256').hexdigest()
        source_hash = file_hash(original)
        if file_hash(source) != source_hash:
            raise ValueError('Cut changed while it was being frozen')
        muted = view / 'clip.mp4'
        ffmpeg = ['ffmpeg', '-nostdin', '-v', 'error', '-xerror']
        subprocess.run([*ffmpeg, '-copyts', '-i', str(original), '-map', '0:v:0', '-c:v', 'copy',
                        '-map_metadata', '-1', '-map_metadata:s:v', '-1', '-map_chapters', '-1',
                        '-an', '-sn', '-dn', '-movflags', '+faststart', str(muted)], check=True)
        frames = _decoded_frames(original)
        if frames != _decoded_frames(muted):
            raise ValueError('Blind copy differs in decoded frames or timing')
        subprocess.run([*ffmpeg, '-i', str(muted), '-map', '0:v:0', '-vf',
                        'scale=360:320:force_original_aspect_ratio=decrease,tile=4x4:padding=2',
                        '-fps_mode', 'passthrough', '-q:v', '2', str(view/'%04d.jpg')], check=True)
        pages = sorted(view.glob('*.jpg'))
        if len(pages) != math.ceil(len(frames) / 16):
            raise ValueError('Incomplete chronological screening pages')
        report = {'id': label, 'source_sha256': source_hash, 'video_sha256': file_hash(muted),
                  'prompt': prompt, 'prompt_sha256': hashlib.sha256(prompt.encode('utf-8')).hexdigest(),
                  'frames': len(frames), 'pages': len(pages), 'frames_per_page': 16,
                  'presentation_seconds': [float(f[0]) for f in frames],
                  'original_file': original.name, 'reviewer_files': 'view',
                  'scope': 'Silent first video stream; frames and timestamps verified after decoding. '
                           'Pages show every frame in row-major order. In-picture text remains visible.'}
        (packet/'evidence.json').write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding='utf-8')
        packet.rename(out)
    return report


def track_template(source, template_frame, box, first_frame, count, threshold=.11):
    """Measure one rigid feature on final pixels. Missing, occluded or scaled features stay untracked."""
    source = Path(source).resolve(strict=True)
    if any(type(n) is not int for n in (template_frame, first_frame, count, *box)):
        raise ValueError('Frame indices and rectangle dimensions must be integers')
    if min(template_frame, first_frame) < 0 or count <= 0 or not 0 < threshold < 1:
        raise ValueError('Expected nonnegative indices, positive count and threshold between 0 and 1')
    x, y, w, h = box
    with source.open('rb') as handle:
        digest = hashlib.file_digest(handle, 'sha256').hexdigest()
    ff = ['ffmpeg','-nostdin','-v','error','-xerror','-i',str(source),'-map','0:v:0','-an']
    template = subprocess.check_output([*ff,'-vf',f'trim=start_frame={template_frame}',
                        '-frames:v','1','-c:v','png','-f','image2pipe','pipe:1'])
    if not template:
        raise ValueError('Template frame lies beyond the video')
    from PIL import Image
    with Image.open(io.BytesIO(template)) as frame:
        if min(x, y) < 0 or min(w, h) < 1 or x+w > frame.width or y+h > frame.height:
            raise ValueError('Template rectangle outside the image')
        patch = frame.crop((x,y,x+w,y+h)).convert('L')
    if patch.getextrema()[0] == patch.getextrema()[1]:
        raise ValueError('Template has no visible feature')
    levels = max(1, min(3, int(math.log2(min(w,h)))))
    filters = (f'trim=start_frame={first_frame}:end_frame={first_frame+count},'
               f'find_rect=object=feature.pgm:threshold={threshold}:mipmaps={levels},'
               'metadata=mode=add:key=a8.track:value=1,metadata=print:file=-')
    with TemporaryDirectory() as temp:
        patch.save(Path(temp)/'feature.pgm')
        metadata = subprocess.check_output([*ff,'-vf',filters,'-frames:v',str(count),
                         '-fps_mode','passthrough','-f','null','-'],cwd=temp,text=True)
    samples = []
    for row in metadata.split('frame:')[1:]:
        header = re.match(r'(\d+)\s+pts:\s*-?\d+\s+pts_time:\s*([-+.\deE]+)',row)
        if not header or int(header[1]) != len(samples):
            raise ValueError('Unexpected frame order or missing presentation time in FFmpeg output')
        values = dict(re.findall(r'lavfi\.rect\.(x|y|score)=([-+.\deE]+)',row))
        pos = [int(values['x']), int(values['y'])] if values else None
        samples.append({'frame':first_frame+len(samples),'seconds':float(header[2]),
                        'xy':pos,'score':float(values['score']) if values else None})
    if len(samples) != count:
        raise ValueError('Requested interval extends beyond the decoded video')
    with source.open('rb') as handle:
        if digest != hashlib.file_digest(handle, 'sha256').hexdigest():
            raise ValueError('Video changed between template selection and tracking')
    return {'video_sha256':digest, 'template_frame':template_frame, 'box_xywh':list(box),
            'threshold':threshold, 'samples':samples, 'detected':sum(r['xy'] is not None for r in samples),
            'scope':'A single rigid patch at similar size in one shot. Repeated patterns may be ambiguous.'}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('source', type=Path)
    parser.add_argument('--id', help='Neutral reference ID, no channel name')
    parser.add_argument('--out', type=Path, help='New local evidence folder')
    parser.add_argument('--count', type=int, default=12)
    parser.add_argument('--times', type=float, nargs='+')
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument('--select-for', type=Path, metavar='PROJECT_JSON',
                      help='Select available candidates from the catalog in source, for this brief only')
    parser.add_argument('--aspect', action='append', default=[])
    parser.add_argument('--exclude', action='append', default=[])
    parser.add_argument('--include', action='append', default=[])
    mode.add_argument('--technical-only', action='store_true',
                        help='Full decode and technical clues; no screenshots or artistic approval')
    mode.add_argument('--blind-project', type=Path, metavar='PROJECT_JSON',
                      help='Freeze original cut and prepare a neutral muted viewing folder')
    mode.add_argument('--track-box', type=int, nargs=4, metavar=('X','Y','W','H'),
                      help='Follow one visible rigid landmark in the decoded video')
    parser.add_argument('--template-frame', type=int, default=0)
    parser.add_argument('--start-frame', type=int, default=0)
    args = parser.parse_args()
    if args.select_for is None and (args.id is None or args.out is None):
        parser.error('media review requires --id and --out')
    try:
        if args.select_for:
            project = json.loads(args.select_for.read_text('utf-8-sig'))
            query = project.get('brief', {}).get('reference_query', {})
            report = select_references(args.source, project['prompt'],
                    aspects=[*query.get('aspects', []), *args.aspect],
                    exclude=[*query.get('exclude', []), *args.exclude],
                    include=[*query.get('include', []), *args.include])
            content = json.dumps(report, indent=2, ensure_ascii=False)
            if args.out:
                args.out.mkdir(parents=True, exist_ok=True)
                (args.out/'selection.json').write_text(content, encoding='utf8')
            else:
                print(content)
            return
        if args.track_box:
            report = track_template(args.source, args.template_frame, args.track_box, args.start_frame, args.count)
            args.out.mkdir(parents=True, exist_ok=False)
            (args.out/'evidence.json').write_text(json.dumps(report,indent=2), encoding='utf-8')
            print(f"{args.id}: feature detected on {report['detected']}/{args.count} frames")
            return
        report = (blind_packet(args.source, args.id, args.out, args.blind_project) if args.blind_project
                  else technical_review(args.source, args.id, args.out) if args.technical_only
                  else review(args.source, args.id, args.out, args.count, args.times))
    except (ValueError, OSError, subprocess.SubprocessError) as exc:
        parser.exit(1, f'Review preparation failed: {exc}\n')
    if args.blind_project:
        print(f"{report['id']}: {report['frames']} frames; give reviewer only {args.out / 'view'}")
    elif args.technical_only:
        print(f"{report['id']}: decode {report['decode']}; {args.out / 'evidence.json'}")
        if report['decode'] != 'completed':
            parser.exit(1)
    else:
        print(f"{report['id']}: {len(report['samples'])} samples; {args.out / 'sheet.jpg'}")


if __name__ == '__main__':
    main()

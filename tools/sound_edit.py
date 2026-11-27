"""Mix an editable, picture-locked sound score from recordings selected for a brief."""
import argparse
from fractions import Fraction
import hashlib
import json
import math
import os
from pathlib import Path
import random
import re
import subprocess
import sys
import tempfile
import wave

import numpy as np

RATE = 48_000


def _number(value, name):
    if isinstance(value, bool):
        raise ValueError(f'{name} must be a finite number')
    result = float(value)
    if not math.isfinite(result):
        raise ValueError(f'{name} must be a finite number')
    return result


def _digest(path):
    with path.open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def _json(path):
    return json.loads(path.read_text(encoding='utf-8-sig'))


def _decode(source, start, duration, ffmpeg):
    """Preserve a stereo field. Mono recordings use the same channel image on both sides."""
    cmd = [ffmpeg, '-nostdin', '-v', 'error', '-ss', str(start), '-i', str(source),
           '-map', '0:a:0', '-t', str(duration), '-ac', '2', '-ar', str(RATE),
           '-c:a', 'pcm_f32le', '-f', 'f32le', 'pipe:1']
    result = subprocess.run(cmd, capture_output=True)
    if result.returncode:
        raise ValueError(f'{source.name}: {result.stderr.decode(errors="replace").strip()}')
    return np.frombuffer(result.stdout, dtype='<f4').reshape(-1, 2).copy()


def _position(cue, data, bus):
    distance = _number(cue.get('distance_m', 1), 'distance_m')
    pan = _number(cue.get('pan', 0), 'pan')
    pan_end = _number(cue.get('pan_end', pan), 'pan_end')
    if distance <= 0 or max(abs(pan), abs(pan_end)) > 1:
        raise ValueError('distance_m must be positive and pan must be between -1 and 1')
    # A distant source has less direct energy and less presence. A short,
    # centred filter preserves the attack time and the stereo recording.
    presence = _number(bus.get('presence_db', 0), 'bus presence_db')
    if not -30 <= presence <= 12:
        raise ValueError('bus presence_db must be between -30 and 12')
    wet = 1 - (1 - min(.56, .14 * math.log2(max(1, distance)))) * 10**(presence/20)
    if wet and len(data) > 2:
        kernel = np.array([1, 2, 3, 4, 3, 2, 1], dtype='f') / 16
        for channel in range(2):
            dry = data[:, channel]
            smooth = np.convolve(np.pad(dry, 3, 'edge'), kernel, mode='valid')
            data[:, channel] = (1-wet)*dry + wet*smooth
    gain = 10 ** ((_number(cue.get('gain_db', 0), 'gain_db') +
                   _number(bus.get('gain_db', 0), 'bus gain_db')) / 20)
    data *= gain / max(1, distance)**.65
    if pan or pan_end:
        position = np.linspace(pan, pan_end, len(data), dtype='f')
        # Centre preserves both channels. An edge folds the stereo source
        # towards that speaker, retaining content from the opposite side.
        mid = data.mean(axis=1)
        side = (data[:, 0] - data[:, 1]) * .5 * (1 - np.abs(position))
        data[:, 0] = (mid + side) * np.sqrt(1-position)
        data[:, 1] = (mid - side) * np.sqrt(1+position)
    for name, default, reverse in [('fade_in_s', .002, False), ('fade_out_s', .012, True)]:
        seconds = _number(cue.get(name, default), name)
        if seconds < 0:
            raise ValueError(f'{name} must be nonnegative')
        count = min(len(data), round(RATE*seconds))
        if count:
            edge = data[::-1] if reverse else data
            edge[:count] *= np.linspace(0, 1, count, dtype='f')[:, None]


def _select(cue, sources, counts):
    if 'source' in cue and 'pool' in cue:
        raise ValueError('A cue may specify one source or a pool')
    surface = cue.get('surface')
    if 'pool' in cue:
        pool = cue['pool']
    elif 'source' in cue:
        pool = [cue['source']]
    elif surface:
        kind = cue.get('kind', 'footstep')
        pool = [key for key, source in sources.items() if source.get('kind') == kind]
    else:
        raise ValueError('A cue needs a source, a pool or a contact surface')
    if not isinstance(pool, list) or not pool or any(s not in sources for s in pool):
        raise ValueError(f'Unknown or empty source pool: {pool}')
    eligible = tuple(s for s in pool if not surface or surface in sources[s].get('surfaces', []))
    if not eligible:
        raise ValueError(f'No recording for surface {surface!r} in {pool}')
    index = counts.get(eligible, 0)
    counts[eligible] = index + 1
    return eligible[index % len(eligible)]


def _library_sources(edit, folder, cues):
    references = edit.get('libraries', [])
    if not isinstance(references, list):
        raise ValueError('libraries must contain catalog paths')
    if not references and any('source' not in cue and 'pool' not in cue and cue.get('surface')
                              for cue in cues):
        references = ['bundled:footsteps']
    entries = {}
    for reference in references:
        manifest = (Path(__file__).resolve().parents[1]/'assets/audio/footsteps/manifest.json'
                    if reference == 'bundled:footsteps' else folder/reference)
        library = _json(manifest)
        for name, row in library['files'].items():
            if name in entries:
                raise ValueError(f'Duplicate source ID across libraries: {name}')
            entries[name] = {**row, 'path': str((manifest.parent/row['path']).resolve()),
                             'origin': row.get('origin', library.get('source', '')),
                             'license': row.get('license', library.get('license', ''))}
    return entries


def render_sound(project_path, output_wav, *, frame_count=None, fps=None, dialogue=()):
    """Read project.sound_edit (inline or a JSON path), return report, write WAV and .wav.json.

    Source paths are relative to the file containing the edit. Cue frames
    start at 1; end_frame is exclusive. source_in_s/attack_s are measured
    from the recording's beginning. The attack lands at the named frame.
    """
    project_path = Path(project_path).resolve()
    project = _json(project_path)
    edit = project.get('sound_edit')
    story = project.get('story', {})
    if edit is None:
        if story.get('audio', {}).get('mode') == 'silent':
            edit = {'mode': 'silence'}
        elif dialogue:
            edit = {'mode': 'recorded', 'cues': [], 'sources': {}}
    edit_path = project_path
    if isinstance(edit, str):
        edit_path = (project_path.parent / edit).resolve()
        edit = _json(edit_path)
    if not isinstance(edit, dict) or edit.get('mode') not in ('recorded', 'silence'):
        raise ValueError('sound_edit.mode must be recorded or silence')
    cadence = Fraction(str(fps if fps is not None else story.get('fps')))
    total_frames = frame_count if frame_count is not None else story.get('frames')
    if type(total_frames) is not int or total_frames < 1 or cadence <= 0:
        raise ValueError('Expected positive frame count and cadence')
    if story.get('frames') is not None and story['frames'] != total_frames:
        raise ValueError('Picture frame count and project timeline disagree')
    if story.get('fps') is not None and Fraction(str(story['fps'])) != cadence:
        raise ValueError('Picture cadence and project timeline disagree')
    count = round(total_frames * RATE / cadence)
    ffmpeg = os.environ.get('FFMPEG') or 'ffmpeg'
    cues = edit.get('cues', [])
    sources = edit.get('sources', {})
    if not isinstance(cues, list) or not isinstance(sources, dict):
        raise ValueError('Expected a list of cues and a source dictionary')
    buses = edit.get('buses', {})
    if not isinstance(buses, dict) or any(not isinstance(bus,dict) for bus in buses.values()):
        raise ValueError('buses must map editorial roles to audio settings')
    library = _library_sources(edit, edit_path.parent, cues)
    if library.keys() & sources.keys():
        raise ValueError('Duplicate source ID between sound edit and library')
    sources = {**library, **sources}
    # The skit entry point already has timed dialogue recordings. Keep their
    # original offsets and level when placing them alongside an authored bed.
    if dialogue:
        if edit['mode'] == 'silence':
            raise ValueError('Intentional silence conflicts with timed dialogue')
        cues, sources = list(cues), dict(sources)
        for name, path, seconds in dialogue:
            key = 'dialogue:' + name
            if key in sources:
                raise ValueError(f'Dialogue source is already named in sound edit: {key}')
            sources[key] = {'path': os.path.relpath(path, edit_path.parent)}
            cues.append({'source': key, 'role': 'dialogue',
                         'frame': 1+_number(seconds, 'dialogue offset')*float(cadence)})
    if bool(cues) != (edit['mode'] == 'recorded'):
        raise ValueError('Recorded sound needs cues; silence needs an empty score')
    output = Path(output_wav).resolve()
    output.parent.mkdir(parents=True, exist_ok=True)
    protected = {edit_path, project_path, *((edit_path.parent / meta['path']).resolve()
                                            for meta in sources.values())}
    if output in protected or output.with_suffix(output.suffix+'.json') in protected:
        raise ValueError('Output must be different from input files')
    used, counts, events = {}, {}, []
    peak_ceiling = _number(edit.get('ceiling_dbfs', -1.5), 'ceiling_dbfs')
    if peak_ceiling > 0:
        raise ValueError('ceiling_dbfs cannot exceed 0')
    with tempfile.TemporaryDirectory(dir=output.parent) as temp:
        temp = Path(temp)
        mix = np.memmap(temp/'samples', mode='w+', dtype='float32', shape=(count, 2))
        try:
            for cue in sorted(cues, key=lambda row: _number(row['frame'], 'frame')):
                frame = _number(cue['frame'], 'frame')
                end = _number(cue.get('end_frame', total_frames+1), 'end_frame')
                if not 1 <= frame < end <= total_frames+1:
                    raise ValueError(f'Cue outside picture: frames {frame}..{end}')
                if 'bus' in cue and cue['bus'] not in buses:
                    raise ValueError(f"Unknown sound bus: {cue['bus']}")
                bus = buses.get(cue.get('bus'), {})
                if bus.get('mute', False):
                    events.append({**cue, 'muted': True})
                    continue
                key = _select(cue, sources, counts)
                source = sources[key]
                path = (edit_path.parent / source['path']).resolve()
                if key not in used:
                    sha = _digest(path)
                    if source.get('sha256') and source['sha256'].lower() != sha:
                        raise ValueError(f'Source hash changed: {path}')
                    used[key] = {**source, 'sha256': sha}
                offset = _number(cue.get('source_in_s', source.get('source_in_s', 0)), 'source_in_s')
                attack = _number(cue.get('attack_s', source.get('attack_s', offset)), 'attack_s')
                if not 0 <= offset <= attack:
                    raise ValueError('source_in_s must be nonnegative and precede attack_s')
                anchor = round((frame-1) * RATE / float(cadence))
                begin = anchor - round((attack-offset)*RATE)
                limit = round((end-1)*RATE / float(cadence))
                length = min((limit-begin)/RATE, _number(cue.get('duration_s', (limit-begin)/RATE), 'duration_s'))
                if length <= 0:
                    raise ValueError('duration_s must be positive')
                data = _decode(path, offset, length, ffmpeg)
                if not len(data) or anchor-begin >= len(data):
                    raise ValueError(f'Attack outside selected recording: {key} at {frame}')
                trim_db = _number(source.get('trim_db', 0), 'trim_db')
                data *= 10**(trim_db/20)
                _position(cue, data, bus)
                if not np.isfinite(data).all():
                    raise ValueError(f'Invalid recording samples: {key}')
                head = max(0, -begin)
                low = max(0, begin)
                size = min(len(data)-head, limit-low, count-low)
                if size <= 0:
                    raise ValueError(f'Empty cue after edit: {key} at {frame}')
                mix[low:low+size] += data[head:head+size]
                events.append({**cue, 'selected': key, 'attack_sample': anchor,
                               'mixed_samples': [low, low+size], 'source_in_s': offset, 'attack_s': attack})
            peak = max(float(np.max(np.abs(mix[start:start+RATE]))) for start in range(0,count,RATE))
            gain = 10**(_number(edit.get('master_gain_db', 0), 'master_gain_db')/20)
            if peak:
                gain = min(gain, 10**(peak_ceiling/20)/peak)
            staged = temp/'mix.wav'
            with wave.open(str(staged), 'wb') as wav:
                wav.setparams((2, 2, RATE, count, 'NONE', 'not compressed'))
                for start in range(0, count, RATE):
                    wav.writeframesraw(np.rint(np.clip(mix[start:start+RATE]*gain,-1,1)*32767).astype('<i2').tobytes())
            report = {'mode': edit['mode'], 'intent': edit.get('intent', ''), 'fps': str(cadence),
                      'frame_count': total_frames, 'samples': count, 'rate': RATE, 'sources': used, 'buses': buses,
                      'cues': events, 'master_gain_db': 20*math.log10(gain), 'sample_peak': peak*gain,
                      'sha256': _digest(staged), 'perceptual_review': 'not_performed_by_mixer'}
            manifest = temp/'mix.json'
            manifest.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding='utf8')
            staged.replace(output)
            manifest.replace(output.with_suffix(output.suffix+'.json'))
        finally:
            del mix
    return report


def _stream_clock(path, kind):
    probe = subprocess.run([os.environ.get('FFPROBE') or 'ffprobe', '-v', 'error',
                            '-show_streams', '-show_format', '-of', 'json', str(path)],
                           check=True, capture_output=True, text=True)
    metadata = json.loads(probe.stdout)
    stream = next((row for row in metadata['streams'] if row['codec_type'] == kind
                   and not row.get('disposition', {}).get('attached_pic')), None)
    if stream is None:
        raise ValueError(f'{path}: no {kind} stream')
    if stream.get('duration_ts') is not None and stream.get('time_base'):
        duration = Fraction(stream['duration_ts']) * Fraction(stream['time_base'])
    else:
        duration = Fraction(stream.get('duration') or metadata['format']['duration'])
    origin = Fraction(metadata['format'].get('start_time') or '0')
    delay = max(0, Fraction(stream.get('start_time') or '0') - origin)
    return duration + delay, delay


def _measure(path, ffmpeg):
    cmd = [ffmpeg, '-nostdin', '-hide_banner', '-i', str(path), '-map', '0:a:0',
           '-af', 'loudnorm=print_format=json', '-f', 'null', '-']
    measured = subprocess.run(cmd, check=True, capture_output=True, text=True)
    blocks = re.findall(r'\{[^{}]*"input_i"[^{}]*\}', measured.stderr)
    if not blocks:
        raise ValueError(f'{path}: FFmpeg did not return loudness measurements')
    result = json.loads(blocks[-1])
    return tuple(float(result[field]) for field in ('input_i', 'input_tp'))


def compare_sound(first, second, folder, *, picture=None, levels='matched'):
    """Create a blind pair from complete edits. Static gains are logged outside view/.

    Matched mode lowers the louder master to the quieter one. Use authored
    levels to judge balance in the actual film or to compare intentional quiet.
    """
    if levels not in ('matched', 'authored'):
        raise ValueError('levels must be matched or authored')
    paths = [Path(first).resolve(), Path(second).resolve()]
    folder = Path(folder).resolve()
    if folder.exists():
        raise FileExistsError(f'Choose a new comparison folder: {folder}')
    clocks = [_stream_clock(p, 'audio') for p in paths]
    if picture:
        picture = Path(picture).resolve()
        reference, delay = _stream_clock(picture, 'video')
        if delay > .001:
            raise ValueError('The common picture must start at the edit origin')
    else:
        reference = clocks[0][0]
    if any(abs(duration-reference) > Fraction(1,50) for duration, _ in clocks):
        raise ValueError('Sound edits and common picture must cover the same interval')
    count = round(RATE*reference)
    ffmpeg = os.environ.get('FFMPEG') or 'ffmpeg'
    folder.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=folder.parent) as stage:
        stage = Path(stage)
        publish = stage/'pair'
        view = publish/'view'
        view.mkdir(parents=True)
        records = []
        for index, (path, (_, delay)) in enumerate(zip(paths, clocks)):
            pcm = stage/f'source{index}.wav'
            filters = (f'aresample={RATE},asetpts=PTS-STARTPTS,adelay={round(delay*RATE)}S:all=1,'
                       f'apad=whole_len={count},atrim=end_sample={count}')
            subprocess.run([ffmpeg, '-nostdin', '-v', 'error', '-i', str(path), '-map', '0:a:0',
                            '-af', filters, '-ac', '2', '-c:a', 'pcm_f32le', str(pcm)], check=True)
            integrated, peak = _measure(pcm, ffmpeg)
            records.append({'source': str(path), 'sha256': _digest(path), 'gain_db': 0.,
                            'integrated_lufs': integrated if math.isfinite(integrated) else None,
                            'true_peak_dbtp': peak if math.isfinite(peak) else None,
                            'leading_silence_samples': round(delay*RATE)})
        reason = 'Preserve authored mix levels.'
        if levels == 'matched':
            if any(row['integrated_lufs'] is None for row in records):
                reason = 'One or both edits are silent, below gate or too short for LUFS; levels retained.'
            else:
                target = min(min(row['integrated_lufs'],
                                 row['integrated_lufs'] - 1.5 - row['true_peak_dbtp'])
                             for row in records)
                for row in records:
                    row['gain_db'] = target-row['integrated_lufs']
                reason = 'Static gain only. Match the quieter edit with at least 1.5 dB of true-peak headroom.'
        order = [0, 1]
        random.SystemRandom().shuffle(order)
        for letter, index in zip(('A', 'B'), order):
            row = records[index]
            wav = (stage if picture else view)/(letter+'.wav')
            subprocess.run([ffmpeg, '-nostdin', '-v', 'error', '-i', str(stage/f'source{index}.wav'),
                            '-af', f"volume={row['gain_db']:.8f}dB", '-map_metadata', '-1',
                            '-c:a', 'pcm_s24le', str(wav)], check=True)
            final = wav
            if picture:
                final = view/(letter+'.mp4')
                subprocess.run([ffmpeg, '-nostdin', '-v', 'error', '-i', str(picture), '-i', str(wav),
                                '-map', '0:v:0', '-map', '1:a:0', '-map_chapters', '-1',
                                '-map_metadata', '-1', '-c:v', 'copy', '-c:a', 'aac', '-b:a', '256k',
                                '-movflags', '+faststart', str(final)], check=True)
            post_i, post_tp = _measure(final, ffmpeg)
            row.update(presented=final.name, presented_sha256=_digest(final),
                       presented_lufs=post_i if math.isfinite(post_i) else None,
                       presented_true_peak=post_tp if math.isfinite(post_tp) else None)
        result = {'levels': levels, 'method': reason, 'samples': count,
                  'picture_sha256': _digest(picture) if picture else None, 'sources': records}
        (publish/'key.json').write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding='utf8')
        publish.rename(folder)
    return result


if __name__ == '__main__' and sys.argv[1:2] == ['compare']:
    parser = argparse.ArgumentParser(description=compare_sound.__doc__)
    parser.add_argument('first', type=Path)
    parser.add_argument('second', type=Path)
    parser.add_argument('new_folder', type=Path)
    parser.add_argument('--picture', type=Path)
    parser.add_argument('--levels', choices=('matched', 'authored'), default='matched')
    args = parser.parse_args(sys.argv[2:])
    compare_sound(args.first, args.second, args.new_folder, picture=args.picture, levels=args.levels)
    print(args.new_folder/'view')
elif __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('project', type=Path)
    parser.add_argument('output', type=Path)
    args = parser.parse_args()
    result = render_sound(args.project, args.output)
    print(f"{args.output}: {result['frame_count']} frames, {result['samples']} stereo samples")

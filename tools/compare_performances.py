"""Play two matched passages side by side in real time with the right-hand soundtrack."""
import argparse
from fractions import Fraction
import json
import math
import os
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory


def video_info(path):
    streams = json.loads(subprocess.check_output([
        'ffprobe', '-v', 'error', '-show_streams', '-show_format', '-of', 'json', str(path)
    ]))
    stream = next(s for s in streams['streams'] if s['codec_type'] == 'video')
    duration = float(stream.get('duration') or streams['format']['duration'])
    return duration, Fraction(stream['avg_frame_rate']), int(stream['width']), int(stream['height'])


def compare(left, right, output, start_left=0.0, start_right=0.0, seconds=None):
    left, right = Path(left).resolve(strict=True), Path(right).resolve(strict=True)
    output = Path(output).resolve()
    if output.suffix.lower() != '.mp4':
        raise ValueError('Use an MP4 output path')
    if output.exists():
        raise FileExistsError(output)
    if any(not math.isfinite(x) or x < 0 for x in (start_left, start_right)):
        raise ValueError('Starts must be finite and nonnegative')
    left_duration, _, _, _ = video_info(left)
    right_duration, rate, width, height = video_info(right)
    available = min(left_duration-start_left, right_duration-start_right)
    duration = available if seconds is None else seconds
    if not math.isfinite(duration) or not 0 < duration <= available + 0.000001:
        raise ValueError('Requested range is outside the common available duration')
    if rate <= 0:
        raise ValueError('No valid video frame rate')
    # Use the revised shot as the viewing format. Preserve both original compositions.
    factor = min(1.0, 768/max(width,height))
    cell_width = max(2,2*round(width*factor/2))
    cell_height = max(2,2*round(height*factor/2))
    fit = (f'setpts=PTS-STARTPTS,fps={rate},scale={cell_width}:{cell_height}:force_original_aspect_ratio=decrease:'
           f'force_divisible_by=2:reset_sar=1,pad={cell_width}:{cell_height}:(ow-iw)/2:(oh-ih)/2')
    graph = f'[0:v:0]{fit}[a];[1:v:0]{fit}[b];[a][b]hstack=shortest=1[v]'
    output.parent.mkdir(parents=True,exist_ok=True)
    with TemporaryDirectory(dir=output.parent) as folder:
        movie = Path(folder)/'comparison.mp4'
        subprocess.run([
            'ffmpeg','-nostdin','-v','error','-xerror','-ss',str(start_left),'-i',str(left),
            '-ss',str(start_right),'-i',str(right),'-filter_complex',graph,'-map','[v]','-map','1:a:0?',
            '-t',str(duration),'-c:v','libx264','-crf','17','-preset','fast','-pix_fmt','yuv420p',
            '-c:a','aac','-b:a','192k','-movflags','+faststart',str(movie)
        ],check=True)
        actual, actual_rate, actual_w, actual_h = video_info(movie)
        if (abs(actual-duration) > float(1/rate)+.001 or
                (actual_w,actual_h)!=(2*cell_width,cell_height) or actual_rate!=rate):
            raise ValueError('Comparison dimensions, duration or cadence differ from the requested passage')
        # Publish without overwriting a result created by a concurrent comparison.
        if os.name == 'nt':
            movie.rename(output)
        else:
            output.hardlink_to(movie)
    return output


if __name__ == '__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('left',type=Path)
    parser.add_argument('right',type=Path)
    parser.add_argument('output',type=Path)
    parser.add_argument('--start-left',type=float,default=0)
    parser.add_argument('--start-right',type=float,default=0)
    parser.add_argument('--seconds',type=float)
    args=parser.parse_args()
    print(compare(args.left,args.right,args.output,args.start_left,args.start_right,args.seconds))

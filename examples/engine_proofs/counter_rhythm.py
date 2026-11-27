"""Render an editable two-voice graphic score with one clock for image and sound."""
import argparse
import base64
from functools import lru_cache
import hashlib
import io
import json
import math
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
import wave
import xml.etree.ElementTree as ET

import numpy as np
from PIL import Image, ImageColor, ImageDraw, ImageFont

ROOT = next(p for p in Path(__file__).resolve().parents if (p/'tools/media_color.py').is_file())
sys.path.insert(0, str(ROOT))
from tools.media_color import SRGB_VIDEO_ARGS

SIZE = (640, 400)
FPS = 24
FRAMES = 132
RATE = 48000
SVG = 'http://www.w3.org/2000/svg'
ET.register_namespace('', SVG)
SCORE = {
    'fps': FPS, 'frames': FRAMES, 'start_frame': 12, 'bar_frames': 48, 'bars': 2,
    'voices': [
        {'id': 'wood', 'positions': [0, 2, 4], 'division': 6, 'tone_hz': 868, 'pan': -.42},
        {'id': 'skin', 'positions': [0, 3], 'division': 6, 'tone_hz': 117, 'pan': .38},
    ],
}
INK, PAPER = '#282a2b', '#f4eedf'


def events(score):
    attacks = []
    for bar in range(score['bars']+1):
        for voice in score['voices']:
            for index, pos in enumerate(voice['positions']):
                if bar == score['bars'] and pos:
                    continue
                offset, rem = divmod(pos*score['bar_frames'], voice['division'])
                if rem:
                    raise ValueError('Each attack must land on a displayed frame')
                f = score['start_frame'] + bar*score['bar_frames'] + offset
                if not 0 <= f < score['frames']:
                    raise ValueError('Attack lies outside the edit')
                attacks.append((f, voice['id'], index))
    return sorted(attacks)


def element(parent, tag, **attrs):
    return ET.SubElement(parent, f'{{{SVG}}}{tag}', {k.replace('_','-'):str(v) for k,v in attrs.items()})


def score_art(score):
    svg = ET.Element(f'{{{SVG}}}svg', {'width':'640','height':'400','viewBox':'0 0 640 400'})
    defs = element(svg,'defs')
    styles = []
    for family, filename in [('Headline','unbounded-cyrillic-900-normal.woff2'),
                             ('Label','manrope-cyrillic-600-normal.woff2'),
                             ('Number','manrope-latin-800-normal.woff2')]:
        blob = base64.b64encode((ROOT/'fonts'/filename).read_bytes()).decode()
        element(defs,'metadata',id=family).text = blob
        styles.append(f"@font-face{{font-family:{family};src:url(data:font/woff2;base64,{blob})}}")
    element(defs,'style').text = '\n'.join(styles)
    element(svg,'rect',id='paper',x=0,y=0,width=640,height=400,fill=PAPER)
    header=element(svg,'g',id='title')
    element(header,'text',x=31,y=63,font_family='Headline',font_size=34,fill=INK).text='Три против двух'
    element(header,'line',x1=33,y1=89,x2=607,y2=89,stroke=INK,stroke_width=2)
    # The six grid intervals are shared by both voices; the right barline is the next downbeat.
    start,end=150,588
    staff=element(svg,'g',id='staff',**{'data-start':start,'data-end':end})
    for i in range(7):
        x=start+(end-start)*i/6
        element(staff,'line',x1=x,y1=117,x2=x,y2=310,stroke='#b8b3a8' if i in (0,6) else '#dcd6c9',stroke_width=1)
        element(staff,'line',x1=x,y1=323,x2=x,y2=330 if i in (0,6) else 327,stroke=INK,stroke_width=1)
    element(staff,'line',x1=start,y1=323,x2=end,y2=323,stroke=INK,stroke_width=1)
    element(staff,'text',x=326,y=356,font_family='Label',font_size=15,fill=INK).text='один такт'
    for voice,y,ink,rest,shape in zip(score['voices'],(166,258),('#204fa7','#b94329'),('#9ab1d3','#ddad92'),('bar','dot')):
        group=element(svg,'g',id=voice['id'],**{'data-ink':ink,'data-rest':rest,'data-shape':shape})
        element(group,'text',x=39,y=y+23,font_family='Number',font_size=66,fill=ink).text=str(len(voice['positions']))
        element(group,'line',x1=start,y1=y,x2=end,y2=y,stroke=ink,stroke_width=1.25)
        for i,pos in enumerate(voice['positions']):
            x=start+(end-start)*pos/voice['division']
            note=element(group,'g',id=f"{voice['id']}-{i}",**{'data-x':x,'data-y':y})
            if shape=='bar':
                element(note,'polygon',points=f'{x-7},{y-15} {x+11},{y-15} {x+6},{y+15} {x-12},{y+15}',fill=rest)
            else:
                element(note,'circle',cx=x,cy=y,r=13,fill=rest)
    return ET.tostring(svg,encoding='utf-8',xml_declaration=True)


class Artwork:
    def __init__(self, raw, size):
        self.xml=ET.fromstring(raw)
        self.size=size
        self.scale=size[0]/SIZE[0]
        if not math.isclose(size[1],SIZE[1]*self.scale):
            raise ValueError('Export must preserve the SVG aspect')
        self.nodes={v.get('id'):v for v in self.xml.iter() if v.get('id')}
        self.ink={}
        # Supersampling below is shared with the static editable paths and lettering.
        self.base=Image.new('RGB',size)
        d=ImageDraw.Draw(self.base)
        for e in self.xml.iter():
            tag=e.tag.rsplit('}',1)[-1]
            def v(k):
                return float(e.attrib[k])*self.scale
            if tag=='rect':
                d.rectangle((v('x'),v('y'),v('x')+v('width'),v('y')+v('height')),e.get('fill'))
            elif tag=='line':
                d.line((v('x1'),v('y1'),v('x2'),v('y2')),e.get('stroke'),max(1,round(v('stroke-width'))))
            elif tag=='text':
                fontdata=base64.b64decode(self.nodes[e.get('font-family')].text)
                font=ImageFont.truetype(io.BytesIO(fontdata),round(v('font-size')))
                d.text((v('x'),v('y')),e.text,fill=e.get('fill'),font=font,anchor='ls')
            elif tag=='polygon':
                pts=[tuple(float(x)*self.scale for x in pair.split(',')) for pair in e.get('points').split()]
                d.polygon(pts,e.get('fill'))
            elif tag=='circle':
                x,y,r=v('cx'),v('cy'),v('r')
                d.ellipse((x-r,y-r,x+r,y+r),e.get('fill'))
        for g in self.xml.findall(f'{{{SVG}}}g'):
            if g.get('data-ink'):
                self.ink[g.get('id')]=(g.get('data-ink'),g.get('data-rest'),g.get('data-shape'))
        # Stationary fine paper grain avoids boiling or time-varying noise on the print.
        rng=np.random.default_rng(304)
        h,w=self.base.height,self.base.width
        grain=rng.normal(0,1.45,(h,w,1)).astype(np.float32)
        self.base=Image.fromarray(np.clip(np.asarray(self.base,dtype=np.float32)+grain,0,255).astype('uint8'))

    def point(self,voice,note):
        n=self.nodes[f'{voice}-{note}']
        return float(n.get('data-x')),float(n.get('data-y'))

    def frame(self,f,score,attacks):
        im=self.base.copy()
        dr=ImageDraw.Draw(im)
        s=self.scale
        staff=self.nodes['staff']
        x0,x1=float(staff.get('data-start')),float(staff.get('data-end'))
        t=f-score['start_frame']
        if 0<=t<=score['bar_frames']*score['bars']:
            phase=(t%score['bar_frames'])/score['bar_frames']
            x=(x0+(x1-x0)*phase)*s
            dr.line((x,117*s,x,310*s),fill='#666257',width=max(1,round(s)))
            dr.polygon([(x-4*s,109*s),(x+4*s,109*s),(x,116*s)],fill=INK)
        for when,voice,note in attacks:
            age=f-when
            if not 0<=age<12:
                continue
            ink,rest,shape=self.ink[voice]
            x,y=self.point(voice,note)
            u=age/12
            impulse=(1-u)**1.45
            color=tuple(round(lo+(hi-lo)*impulse) for lo,hi in zip(ImageColor.getrgb(rest),ImageColor.getrgb(ink)))
            r=1+.42*impulse
            if shape=='bar':
                points=[(x+dx*r,y+dy*r) for dx,dy in [(-7,-15),(11,-15),(6,15),(-12,15)]]
                dr.polygon([(i*s,j*s) for i,j in points],fill=color)
            else:
                radius=13*r
                dr.ellipse(((x-radius)*s,(y-radius)*s,(x+radius)*s,(y+radius)*s),fill=color)
            if age<6:
                # A transient pair of cut-ink strokes gives the attack a distinct leading edge.
                for sign in (-1,1):
                    h=20+age
                    dr.line(((x-4)*s,(y+sign*h)*s,(x+4)*s,(y+sign*(h+1))*s),color,max(1,round((2-age/5)*s)))
        return im


@lru_cache(maxsize=6)
def _default_art(size):
    return Artwork(score_art(SCORE),size)


def picture(frame,size=SIZE):
    return _default_art(tuple(size)).frame(frame,SCORE,events(SCORE))


def synthesize(score,path):
    fps=score['fps']
    mix=np.zeros((round(score['frames']/fps*RATE),2))
    for f,key,i in events(score):
        voice=next(v for v in score['voices'] if v['id']==key)
        freq=voice['tone_hz']
        t=np.arange(round(.58*RATE))/RATE
        onset=1-np.exp(-t/.0015)
        if key=='wood':
            signal=.42*np.exp(-t/.078)*np.sin(2*np.pi*freq*t)
            signal+=.17*np.exp(-t/.031)*np.sin(2*np.pi*freq*2.47*t)
        else:
            phase=2*np.pi*(freq*t+29*.034*(1-np.exp(-t/.034)))
            signal=.57*np.exp(-t/.14)*np.sin(phase)+.12*np.exp(-t/.066)*np.sin(1.52*phase)
        pan=voice['pan']
        sound=signal[:,None]*onset[:,None]*np.sqrt([(1-pan)/2,(1+pan)/2])
        start=round(f/fps*RATE)
        end=min(start+len(t),len(mix))
        mix[start:end]+=sound[:end-start]*(1 if i==0 else .86)
    with wave.open(str(path),'wb') as wav:
        wav.setparams((2,2,RATE,0,'NONE','not compressed'))
        wav.writeframes((np.clip(mix,-.97,.97)*32767).astype('<i2').tobytes())


def encoded_observations(movie,score,art):
    raw=subprocess.check_output(['ffmpeg','-v','error','-i',str(movie),'-map','0:v:0','-pix_fmt','rgb24','-f','rawvideo','-'])
    rgb=np.frombuffer(raw,np.uint8).reshape(-1,SIZE[1],SIZE[0],3)
    audio=subprocess.check_output(['ffmpeg','-v','error','-i',str(movie),'-map','0:a:0','-ac','1','-ar',str(RATE),'-f','f32le','-'])
    samples=np.frombuffer(audio,dtype='<f4')
    if len(rgb)!=score['frames'] or len(samples)<round(score['frames']/score['fps']*RATE)-1024:
        raise ValueError('Missing picture or audio timeline')
    window=768; hop=120
    times=np.arange(0,len(samples)-window,hop)
    magnitudes=abs(np.fft.rfft(np.lib.stride_tricks.sliding_window_view(samples,window)[::hop][:len(times)]*np.hanning(window),axis=1))
    hz=np.fft.rfftfreq(window,1/RATE)
    bands={'wood':(620,2350),'skin':(62,285)}
    result=[]
    for frame,voice,note in events(score):
        x,y=map(round,art.point(voice,note))
        # Separate the centre of the printed note from the black transport line.
        patch=rgb[:,y-4:y+4,x-5:x-2].astype(float).mean(axis=(1,2))
        dist=np.linalg.norm(patch-patch[0],axis=-1)
        found=next((i for i in range(max(0,frame-2),min(frame+3,len(rgb))) if dist[i]>42),None)
        lo,hi=bands[voice]
        env=np.sqrt((magnitudes[:,(hz>=lo)&(hz<=hi)]**2).sum(axis=1))
        sec=(times+window/2)/RATE
        area=np.where((sec>frame/score['fps']-.045)&(sec<frame/score['fps']+.31))[0]
        peak=float(env[area].max())
        onset=next((float(sec[i]) for i in area if env[i]>max(.55,peak*.28)),None)
        delta=round((onset-found/score['fps'])*1000,2) if onset is not None and found is not None else None
        result.append(dict(frame=frame,voice=voice,note=note,visual_onset=found,audio_onset_s=onset,
                           audio_minus_visual_ms=delta,band_peak=round(peak,2)))
    return {'passed':all(z['visual_onset']==z['frame'] and z['audio_minus_visual_ms'] is not None and abs(z['audio_minus_visual_ms'])<25 for z in result),
            'events':result,'audio_bands_hz':bands,'method':'Decoded note-colour ROI onset and STFT attack in the respective voice band. The tighter temporal bound is 25ms.'}


def build(out,scorefile=None,artfile=None):
    started=time.monotonic()
    out.mkdir(exist_ok=False,parents=True)
    score=json.loads(scorefile.read_text('utf8')) if scorefile else SCORE
    raw=artfile.read_bytes() if artfile else score_art(score)
    (out/'scene.svg').write_bytes(raw)
    (out/'score.json').write_text(json.dumps(score,indent=2)+'\n',encoding='utf8')
    shutil.copyfile(__file__,out/'source.py')
    for src in ('LICENSE-manrope','LICENSE-unbounded'):
        shutil.copyfile(ROOT/'fonts'/src,out/src)
    art=Artwork(raw,(SIZE[0]*2,SIZE[1]*2))
    attacks=events(score)
    synthesize(score,out/'score.wav')
    target=out/'cut.mp4'
    with subprocess.Popen(['ffmpeg','-v','error','-nostdin','-f','rawvideo','-s',f'{SIZE[0]}x{SIZE[1]}','-pix_fmt','rgb24',
           '-r',str(score['fps']),'-i','pipe:0','-i',str(out/'score.wav'),'-map','0:v','-map','1:a',*SRGB_VIDEO_ARGS,
           '-c:v','libx264','-crf','16','-threads','2','-pix_fmt','yuv420p','-c:a','aac','-b:a','192k','-movflags','+faststart',str(target)],stdin=subprocess.PIPE) as process:
        for f in range(score['frames']):
            image=art.frame(f,score,attacks)
            if f==60:image.save(out/'native.png')
            process.stdin.write(image.resize(SIZE,Image.Resampling.LANCZOS).tobytes())
        process.stdin.close()
        if process.wait():raise ValueError('MP4 encoding failed')
    optical=encoded_observations(target,score,art)
    with tempfile.TemporaryDirectory(dir=out) as temp:
        shifted=Path(temp)/'delay.mp4'
        subprocess.run(['ffmpeg','-v','error','-i',str(target),'-c:v','copy','-af','adelay=208|208','-c:a','aac','-t',str(score['frames']/score['fps']),str(shifted)],check=True)
        negative=encoded_observations(shifted,score,art)
    (out/'synchrony.json').write_text(json.dumps({'decoded':optical,'delayed_audio':negative,'injected_delay_ms':208},indent=2),encoding='utf8')
    sha=lambda p:hashlib.sha256((out/p).read_bytes()).hexdigest()
    stage=dict(fps=score['fps'],frames=score['frames'],preview=SIZE,native_size=art.size,native_frame=60,camera_cut_frames=[0],
               elapsed_seconds=round(time.monotonic()-started,3),cut_sha256=sha('cut.mp4'),source_sha256=sha('source.py'),
               native_sha256=sha('native.png'),score_sha256=sha('score.json'),scene_sha256=sha('scene.svg'))
    (out/'stage.json').write_text(json.dumps(stage,indent=2),encoding='utf8')
    if not optical['passed'] or negative['passed']:
        raise ValueError('Unexpected synchronization verdict; inspect synchrony.json')


if __name__=='__main__':
    cli=argparse.ArgumentParser(description=__doc__)
    cli.add_argument('--out',type=Path,required=True)
    cli.add_argument('--score',type=Path,help='An edited score.json from an earlier take')
    cli.add_argument('--art',type=Path,help='An edited scene.svg with the existing note IDs')
    args=cli.parse_args()
    build(args.out,args.score,args.art)

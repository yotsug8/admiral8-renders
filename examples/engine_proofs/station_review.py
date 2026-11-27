"""Create the station workspace contract, then replay post-render production checks."""
import argparse
import importlib.util
import json
from pathlib import Path
import sys

import numpy as np
import station_sprint as film
from tools import project_workspace, review_gate, scene_obstacles, prop_transfer, story_review
from tools.detail_capture import capture_detail

STATION_PROMPT = (
    'На рассвете маленький станционный носильщик пытается поднять тяжёлый почтовый мешок. '
    'Поезд трогается. Носильщик слышит последний звон, подхватывает мешок и обгоняет локомотив.'
)


def write(path,doc):
    temp=path.with_suffix('.tmp')
    temp.write_text(json.dumps(doc,ensure_ascii=False,indent=2,allow_nan=False)+'\n',encoding='utf8')
    temp.replace(path)


def plan(root):
    if not root.exists():project_workspace.create(root.parent,root.name,STATION_PROMPT)
    path=root/'project.json';doc=json.loads(path.read_text('utf8'))
    if doc.get('prompt')!=STATION_PROMPT:
        raise ValueError('Unexpected project prompt')
    shots=[('lift',[0,45],'Показать малый рост, усилие и тяжёлую сумку в общей географии с поездом.'),
           ('bell',[45,72],'Поворот к качающемуся колоколу, пустая рука опускается и второй раз захватывает ушко.'),
           ('race',[72,116],'Обе дорожки и один полосатый столб позволяют увидеть, кто первым вырвался вперёд.'),
           ('finish',[116,144],'Лис остановился за отметкой и ждёт, пока подходит локомотив.')]
    beats=[('grip','lift',[0,26],'Вцепляется обеими руками, тяжело приподнимает мешок на несколько сантиметров.','prop_transfer'),
           ('depart','lift',[26,45],'Мешок падает и остаётся без руки; поезд уже трогается вдоль перрона перед звоном.','observation'),
           ('alarm','bell',[45,56],'Замечает последний звон, поворачивается к качающемуся колоколу.','observation'),
           ('pickup','bell',[56,72],'Уже после звонка снова замыкает руку на ручке, отрывает мешок от плит перрона.','prop_transfer'),
           ('pass','race',[72,116],'Выстреливает со старта с мешком, обгоняет перед локомотива; первым проходит отметку.','obstacle_route'),
           ('wait','finish',[116,144],'Уже впереди, с сумкой на перроне оборачивается на припозднившийся локомотив.','observation')]
    doc.update(schema_version=2,brief={'format':'6 s, 16:9 at 24 FPS, original physical miniature.','sound':'Synthesised train, two bell strokes, footsteps and original score.'},
               shots=[dict(id=name,frames=frames,purpose=purpose) for name,frames,purpose in shots])
    doc['story']=dict(world='Авторская почтовая станция в горной долине на рассвете',
        hero='Маленький лис-носильщик',items=['Почтовый мешок','Паровоз','Станционный колокол'],
        payoff='С тяжёлой почтой успевает обогнать уже тронувшийся поезд и ждать его по другую сторону станционной отметки.',
        freedom='Материалы миниатюры, внешность носильщика и музыка авторские.',
        fps=24,frames=144,target_size=[1280,720],named_assets=[],beats=[])
    for name,shot,frames,action,kind in beats:
        beat=dict(id=name,shot=shot,frames=frames,action=action,interaction=kind,checks=[] if kind=='observation' else [kind])
        if name=='pickup':
            beat['interaction']=['prop_transfer','grip_sequence']
            beat['checks']=['prop_transfer','grip_sequence']
        if kind=='obstacle_route':
            beat['interaction']=['obstacle_route','screen_motion']
            beat['checks']=['obstacle_route','screen_motion']
            beat['motion_events']=['acceleration','overtake','exit']
            beat['route_scope']=dict(tracks=['porter','bag'],obstacles=['signal_post','bench','canopy'])
        doc['story']['beats'].append(beat)
    domains={'story':'Тот, кто тащит груз, первым проходит станционную отметку.',
         'acting':'Вес мешка, реакция на колокол, распрямление и взгляд назад после остановки.',
         'camera':'Голова поезда и носильщик видны на одном непрерывном плане обгона.',
         'motion_contacts':'Пальцы на ушке сумки; ноги меняют опору; проверка пути у стоек и скамей.',
         'assets_environment':'Перрон, рельсы, видимый локомотив, неподвижный семафор и станционные часы.',
         'materials':'Швы на холсте, эмаль паровоза, металлический край колокола, разделение шерсти/кителя.',
         'light_color_depth':'Тёплый утренний свет, дальняя гряда и холодный средний план отделены от лица.',
         'effects':'Предметная причина реакции видна в качании колокола.',
         'audio':'Два удара последнего звонка и быстрые шаги в музыкальном размере.',
         'export':'Полный декод H.264 и AAC, 144 кадра, стабильные 24 FPS.',
         'references':'Ориентиры на площадке в P2 и пауза перед действием в N1.',
         'branding':'Дешёвый машинный и слепой художественный просмотр без подписей.'}
    for row in doc['requirements']:
        row['criterion']=domains[row['domain']]
        row['method']='Сверить необходимый отрезок с итоговым MP4 и сохранить реальный результат.'
    doc['review']['author']='station_sprint author'
    if doc['review'].get('preview',{}).get('contract_sha256') != story_review.story_digest(doc):
        doc['status']='blocking'
        doc['next_step']='Собрать дешёвый цветной проход, выполнить реальные предметные/пространственные проверки и показать монтаж без задачи.'
    write(path,doc)
    errors=review_gate.validate(path,stage='plan')
    if errors:raise ValueError(errors)


def contact_track(model,times):
    ref=model.pose(1)
    actor=model.porter(1,'staged');bag=model.parcel(1,'staged')
    pts=actor['positions'];sack=bag['positions']
    # Pick a fixed vertex on each of the two closed fingers and its nearest
    # actual handle vertex. Preserve topology identities on every subframe.
    glove=[];handle=[]
    for i,side in enumerate((-1,1)):
        target=ref['handle']+model.vec(side*.034,0,.006)
        lo,hi=actor.get('grip_pads',[(0,len(pts))]*2)[i]
        start,stop=bag.get('grip_socket',(0,len(sack)))
        pad_id=lo+int(np.argmin(np.linalg.norm(pts[lo:hi]-target,axis=1)))
        glove.append(pad_id);handle.append(start+int(np.argmin(np.linalg.norm(sack[start:stop]-pts[pad_id],axis=1))))
    pads=[];grips=[];centers=[]
    for t in times:
        pads.append(model.porter(t,'staged')['positions'][glove])
        grips.append(model.parcel(t,'staged')['positions'][handle])
        centers.append([model.pose(t)['bag']])
    return np.array(pads),np.array(grips),np.array(centers)


def attachments(root,video,source,beat,first,last,grab,film):
    start=first/film.FPS;end=last/film.FPS
    times=np.linspace(start,end,4*(last-first)+1)
    pads,grips,centers=contact_track(film,times)
    pixel=[]
    vt=np.arange(first,last+1)/film.FPS
    for t in vt:
        pixel.append(prop_transfer.visible_prop_pixels(film.scene(t,'staged'),{'Mail sack'},film.camera(t),(256,144)))
    pixel=np.array(pixel)
    spec=dict(fps=24,id='postal-sack',terminal='hand',max_speed_m_s=1.0,grip_tolerance_m=.027,
              wall_tolerance_m=.002,min_visible_fraction=.55,min_visible_pixels=32,min_carry_m=.088,
              beat_id=beat,source_sha256=source['sha256'],video_sha256=video['sha256'])
    track=root/'qa'/f'{beat}.npz'
    np.savez_compressed(track,time=times,ids=np.full((len(times),1),'postal-sack'),
        owner=np.where(times>=grab,'hand','source'),centers=centers,radii=[.32],pads=pads,grips=grips,
        image_time=vt,visible_pixels=pixel[:,:1],projected_pixels=pixel[:,1:],spec=json.dumps(spec))
    doc=dict(kind='prop_transfer',beat_id=beat,source=source,video=video,
             track=prop_transfer.file_record(track,root),interval_s=[start,end])
    write(root/'qa'/f'{beat}-receipt.json',doc)
    return prop_transfer.verify_evidence(root,doc)


def route(root,video,source,film):
    box=scene_obstacles.box
    route=dict(duration=6,obstacles={
        'signal_post':box((3.82,1.37,-.62),(.24,2.75,.26)),
        'bench':box((5.95,.32,-.50),(1.13,.65,.33)),
        'canopy':box((1.5,2.84,-.59),(20,.14,1.65)),
        'bell_column':box((-2.55,.90,-.19),(.069,1.81,.069))},tracks={})
    # Conservative occupied envelopes computed from the actual deformed solids
    # over every subframe. Enlarge by 12 mm for the bounded intersample change.
    ts=np.arange(6*48+1)/48
    for name,geometry in [('porter',film.porter),('bag',film.parcel)]:
        lo=np.full(3,np.inf);hi=-lo;keys=[]
        for t in ts:
            pose=film.pose(t)
            translation=film.vec(pose['root'],0,0) if name=='porter' else pose['bag']
            points=geometry(t,'staged')['positions']-translation
            lo=np.minimum(lo,points.min(axis=0));hi=np.maximum(hi,points.max(axis=0))
            keys.append([float(t),translation.tolist()])
        route['tracks'][name]={'hull':box((hi+lo)/2,hi-lo+.024),'keys':keys}
    path=root/'qa/station-route.json';write(path,route)
    result=scene_obstacles.write_receipt(path,root/video['path'],root/source['path'],root/'qa/route-receipt.json',root)
    return result['result']['hits']


def departure_marks(model,t):
    """Measure an actual locomotive wheel face relative to a fixed station post in the stage render."""
    meshes=model.scene(t,'staged')
    size=(320,180)
    rows=[]
    for mesh in meshes:
        xyz=mesh['positions'][mesh['triangles']].mean(axis=1)
        colors=np.broadcast_to((12,12,12),(len(xyz),3)).copy()
        if mesh['name']=='Steam locomotive':
            cx=model.engine_front(t)-.41
            chosen=(np.abs(xyz[:,0]-cx)<.20)&(np.abs(xyz[:,1]-.337)<.19)&(xyz[:,2]>-1.84)&(xyz[:,2]<-1.76)
            colors[chosen]=[245,15,15]
        if mesh['name']=='Station platform and rails':
            chosen=(np.abs(xyz[:,0]+2.55)<.05)&(xyz[:,1]>.07)&(xyz[:,1]<1.82)&(np.abs(xyz[:,2]+.19)<.047)
            colors[chosen]=[15,245,15]
        rows.append(dict(positions=mesh['positions'],triangles=mesh['triangles'],color=colors))
    view=np.asarray(model.render_frame(rows,*model.camera(t),size=size,lighting='flat',background=(12,12,12)))
    result=[]
    for channel in (0,1):
        ys,xs=np.where(view[...,channel]>140)
        if not len(xs):raise ValueError('Departure marker occluded in the production camera')
        result.append(float(xs.mean()/size[0]))
    return result[0]-result[1]


def event_order(root,video,source,film):
    end=71/film.FPS;ts=np.linspace(0,end,285)
    windows=[dict(state='grip',interval_s=[.62,.98],min_s=.27),
             dict(state='clear',interval_s=[1.32,2.20],min_s=.62),
             dict(state='grip',interval_s=[2.67,2.94],min_s=.21)]
    spec=dict(beat_id='pickup',fps=24,touch_m=.027,clear_m=.15,phases=windows,
              source_sha256=source['sha256'],video_sha256=video['sha256'])
    def measure(model):
        pads,grips,centers=contact_track(model,ts)
        geometry=prop_transfer.contact_sequence(ts,pads,grips,windows,touch_m=.027,clear_m=.15,max_gap_s=1/24)
        dx=model.engine_front(1.75)-model.engine_front(1.05)
        screen=departure_marks(model,1.75)-departure_marks(model,1.05)
        lift=float(model.pose(2.94)['bag'][1]-model.pose(2.36)['bag'][1])
        return {'passed':bool(geometry['passed'] and dx>.15 and screen>.012 and lift>.12),
                'grasp_sequence':geometry,'engine_m_before_last_bell':float(dx),
                'engine_wheel_screen_widths_relative_to_fixed_bell_post':screen,
                'bag_rise_m_after_bell':lift},pads,grips
    result,pads,grips=measure(film)
    track=root/'qa/regrasp.npz'
    np.savez_compressed(track,time=ts,pads=pads,grips=grips,image_time=np.arange(72)/24,spec=json.dumps(spec))
    doc=dict(kind='grip_sequence',beat_id='pickup',source=source,video=video,
             track=prop_transfer.file_record(track,root),interval_s=[0,end])
    write(root/'qa/regrasp-receipt.json',doc)
    recorded={'current':result}
    baseline=root/'qa/second-cut/station_sprint.py'
    if baseline.is_file():
        version=importlib.util.spec_from_file_location('station_previous',baseline)
        previous=importlib.util.module_from_spec(version);version.loader.exec_module(previous)
        recorded['previous']=measure(previous)[0]
        recorded['previous_source']=prop_transfer.file_record(baseline,root)
    write(root/'qa/departure-order.json',recorded)
    errors=prop_transfer.verify_evidence(root,doc)
    if not result['passed']:errors.append('arrival and departure order failed')
    if recorded.get('previous',{}).get('passed'):errors.append('known bad choreography unexpectedly passed')
    return errors


def evidence(root):
    # The render step records the actual scene that made this cut. Later
    # exporter edits must never overwrite that source during a replay.
    source_path=root/'source/station_sprint.py'
    version=importlib.util.spec_from_file_location('rendered_station',source_path)
    film=importlib.util.module_from_spec(version)
    version.loader.exec_module(film)
    doc=json.loads((root/'project.json').read_text('utf8'))
    def proof(name):return prop_transfer.file_record(root/name,root)
    source=proof('source/station_sprint.py');video=proof('renders/last-post.mp4')
    issues=attachments(root,video,source,'grip',0,25,.41,film)
    issues+=attachments(root,video,source,'pickup',56,71,2.62,film)
    issues+=event_order(root,video,source,film)
    obstacles=route(root,video,source,film)
    from tools.screen_motion import verify_evidence
    film.motion_report(root)
    speed=json.loads((root/'qa/sprint.json').read_text('utf8'))['staged']
    rows=speed['samples'];end=rows[-1][0];cam=film.camera(end)
    vertices=np.vstack([film.porter(end,'staged')['positions'],film.parcel(end,'staged')['positions']])
    sx=[film.project(v,cam,(512,288))[0]/512 for v in vertices]
    track=dict(beat_id='pass',fps=24,body_width_m=.51,launch_time=3.09,direction=1,
               samples=rows,final_subject_extent_x=[min(sx),max(sx)],
               source_sha256=source['sha256'],video_sha256=video['sha256'])
    write(root/'qa/screen-track.json',track)
    motion=dict(kind='screen_motion',beat_id='pass',interval_s=[rows[0][0],end],
                source=source,video=video,track=proof('qa/screen-track.json'))
    write(root/'qa/screen-receipt.json',motion)
    issues+=verify_evidence(root,motion,required_events=['acceleration','overtake','exit'])
    frame=51
    capture=capture_detail(root,lambda i,sz:film.render_at(i/24,'staged',sz),frame,
                  (512,288),(1280,720),source['path'],'qa/face-detail.png')
    detail=proof('qa/face-detail.png')
    checks=[dict(kind=kind,**proof(path)) for kind,path in [
        ('prop_transfer','qa/grip-receipt.json'),('prop_transfer','qa/pickup-receipt.json'),
        ('grip_sequence','qa/regrasp-receipt.json'),('obstacle_route','qa/route-receipt.json'),
        ('screen_motion','qa/screen-receipt.json')]]
    rev={'source':source['sha256'],'video':video['sha256']}
    previous = doc['review'].get('preview', {})
    preview = dict(contract_sha256=story_review.story_digest(doc),
        artifacts=[dict(role=k,**v) for k,v in [('source',source),('video',video),('lookdev',detail)]],
        observations={'audio':{'mode':'decoded_not_listened','revision':rev,
                      'note':'Синтезированный PCM и AAC декодированы. Субъективное прослушивание открыто.'},
                      'motion':{'mode':'sampled','revision':rev,
                      'note':'Все кадры декодированы. Момент гонки проверен в отдельном проходе ID-материалов.'}},
        lookdev={'frame':frame,'capture':capture,'revision':{**rev,'lookdev':detail['sha256']},
                 'note':'Проверить родной рендер при 1280×720: глаза и брови лиса, ткань кителя, край колокола, география перрона и глубина поезда.'},
        machine_checks=checks)
    same_revision = (previous.get('contract_sha256') == preview['contract_sha256']
                     and previous.get('lookdev', {}).get('revision') == preview['lookdev']['revision'])
    if same_revision:
        for key in ('reading', 'beat_observations', 'prompt_review', 'observations'):
            if key in previous:
                preview[key] = previous[key]
        preview['lookdev']['note'] = previous['lookdev']['note']
    if not same_revision or not previous.get('reading'):
        doc['status']='awaiting_independent_reading';doc['next_step']='Связать рассказ независимого зрителя с этим SHA и оценить услышанное.'
    defects = doc['review'].get('defects', []) if same_revision else []
    defects = [d for d in defects if d.get('origin') != 'station_numerical_replay']
    defects.extend({'status':'open','origin':'station_numerical_replay','description':str(e)}
                   for e in [*issues,*obstacles])
    doc['review']['defects'] = defects
    doc['review']['preview'] = preview
    write(root/'project.json',doc)
    if issues or obstacles:raise ValueError([issues,obstacles])


if __name__=='__main__':
    cli=argparse.ArgumentParser(description=__doc__)
    cli.add_argument('action',choices=('plan','evidence'))
    cli.add_argument('--out',type=Path,default=film.OUT)
    opts=cli.parse_args()
    (plan if opts.action=='plan' else evidence)(opts.out.resolve())

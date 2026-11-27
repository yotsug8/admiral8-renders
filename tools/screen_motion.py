"""Plan and measure visible movement relative to anchors in an uninterrupted view."""
from statistics import median
import math


def warning_sample(frame, shot, landmarks, groups, camera, project, size):
    """Sample an opaque two-actor scene using its real camera projector and posed meshes.

    groups must include sender and receiver plus all possible occluders. The
    caller supplies facial forward and eye, hand and chest landmarks in world
    coordinates taken from the same pose. For cutout materials supply a custom
    alpha-aware ID pass to warning_exchange instead.
    """
    import numpy as np
    from tools.prop_transfer import visible_prop_pixels

    meshes = [dict(mesh,name=role) for role,parts in groups.items() for mesh in parts]
    row = dict(frame=frame,shot=shot)
    for key in ('sender_eye','sender_forward','sender_hand','receiver_eye','receiver_chest','receiver_hand'):
        row[key] = np.asarray(landmarks[key],float).tolist()
    body = np.concatenate([np.asarray(m['positions']) for m in groups['receiver']])
    feet = body[body[:,1] <= np.min(body[:,1])+.015*np.ptp(body[:,1])]
    row['receiver_foot'] = np.median(feet,axis=0).tolist()
    forward = np.asarray(row['sender_forward'])
    gaze_length = np.linalg.norm(np.subtract(row['receiver_eye'],row['receiver_chest']))
    aim = np.asarray(row['sender_eye'])+gaze_length*forward/max(1e-10,np.linalg.norm(forward))
    for name in ('sender_eye','sender_hand','receiver_eye','receiver_chest','receiver_hand','receiver_foot'):
        row[name+'_px'] = list(project(np.asarray(row[name]),camera,size))
    row['sender_aim_px'] = list(project(aim,camera,size))
    for role in ('sender','receiver'):
        count,alone = visible_prop_pixels(meshes,{role},camera,size)
        eye,hand = row[role+'_eye_px'],row[role+'_hand_px']
        in_frame = all(0<=p[0]<size[0] and 0<=p[1]<size[1] for p in (eye,hand))
        row[role+'_visible'] = count/alone if in_frame and alone>=max(1,.002*size[0]*size[1]) else 0.
    return row


def warning_exchange(rows, *, signal, respond, hazard_first, duck=None, fps=24,
                     min_lead_s=.16, max_gaze_deg=38):
    """Evaluate a two-person warning from posed landmarks and the production camera.

    signal and respond are half-open frame windows. hazard_first is an independently
    measured crossing of the recipient's former occupied space. Points ending in
    _px are projected into the same pixel coordinate system. Visibility is the
    visible/isolated projected area in that view. Frame zero of the supplied track
    shows the pair's neutral hands. An optional duck window requires the actual
    eye to descend relative to the feet in both world Y-up and image Y-down.
    These measurements cannot establish what the viewer understood.
    """
    import numpy as np

    a,b = signal
    c,d = respond
    if (not rows or any(type(f) is not int for f in (a,b,c,d,hazard_first)) or
            not a<b<=c<d or not math.isfinite(fps) or fps<=0 or not 0<max_gaze_deg<90 or
            not math.isfinite(min_lead_s) or min_lead_s<=0):
        raise ValueError('expected ordered cue and response windows on a positive frame clock')
    if duck is not None and (len(duck)!=2 or any(type(f) is not int for f in duck)
                             or not d<=duck[0]<duck[1]):
        raise ValueError('expected a duck window after the response')
    frames = [r['frame'] for r in rows]
    if (any(type(f) is not int for f in frames) or frames!=list(range(frames[0],frames[-1]+1))
            or frames[0]>=a or hazard_first<frames[0]
            or frames[-1]<max(d-1,hazard_first,duck[1]-1 if duck else 0)):
        raise ValueError('sample every frame from a neutral pose through the hazardous pass')
    def coords(key, dimensions):
        values = np.asarray([r[key] for r in rows],float)
        if values.shape!=(len(rows),dimensions) or not np.isfinite(values).all():
            raise ValueError('invalid posed landmark '+key)
        return values
    def lengths(x):
        return np.linalg.norm(x,axis=1)
    def angles(x,y):
        denominator=lengths(x)*lengths(y)
        # A foreshortened ray that projects onto the eye cannot indicate a recipient.
        cos=np.divide((x*y).sum(axis=1),denominator,out=np.full(len(x),-1.),where=denominator>1e-7)
        return np.degrees(np.arccos(np.clip(cos,-1,1)))
    frame=np.asarray(frames)
    world_angle=angles(coords('sender_forward',3),coords('receiver_eye',3)-coords('sender_eye',3))
    eye_px=coords('sender_eye_px',2)
    screen_angle=angles(coords('sender_aim_px',2)-eye_px,coords('receiver_eye_px',2)-eye_px)
    vis=np.asarray([[r['sender_visible'],r['receiver_visible']] for r in rows],float)
    if not np.isfinite(vis).all() or np.any((vis<0)|(vis>1)):
        raise ValueError('visibility must be a finite fraction of the isolated silhouette')
    together=(vis.min(axis=1)>=.45)
    neutral=(frame<a)
    chest=coords('receiver_chest',3)
    chest_px=coords('receiver_chest_px',2)
    torso=lengths(coords('receiver_eye',3)-chest)
    torso_px=lengths(coords('receiver_eye_px',2)-chest_px)
    if np.min(torso)<1e-5 or np.min(torso_px)<1:
        raise ValueError('need distinguishable recipient eye and chest to scale the motion')
    screen_hand=coords('sender_hand_px',2)-eye_px
    cue_move=lengths(screen_hand-np.median(screen_hand[neutral],axis=0))/torso_px
    gap=lengths(coords('receiver_hand',3)-chest)/torso
    gap_px=lengths(coords('receiver_hand_px',2)-chest_px)/torso_px
    base=float(np.median(gap[neutral]))
    base_px=float(np.median(gap_px[neutral]))
    aimed=together & (world_angle<=max_gaze_deg) & (screen_angle<=max_gaze_deg)
    cues=aimed & (cue_move>=.20) & (frame>=a) & (frame<b)
    answers=together & (gap<=.65) & (gap_px<=.8) & (base-gap>=.24) & (base_px-gap_px>=.2)
    def first_sustained(mask, seconds):
        needed=max(2,math.ceil(fps*seconds))
        hits=0
        for f,on in zip(frames,mask):
            hits=hits+1 if on else 0
            if hits==needed:return f-needed+1
        return None
    cue=first_sustained(cues,.125)
    answer=first_sustained(answers & (frame<d),.08)
    exchange=(frame>=a)&(frame<d)
    errors=[]
    if len(set(r['shot'] for r in rows if a<=r['frame']<d))!=1 or not together[exchange].all():
        errors.append('pair_not_continuously_visible_in_one_view')
    if cue is None:
        errors.append('manual_cue_does_not_visibly_address_recipient')
    if answer is None or not c<=answer<d:
        errors.append('recipient_does_not_move_hand_to_chest_in_response_window')
    lead=math.ceil(min_lead_s*fps)
    if cue is not None and answer is not None and answer-cue<lead:
        errors.append('response_precedes_readable_warning')
    if answer is None or hazard_first-answer<lead or hazard_first<d:
        errors.append('hazard_arrives_before_response_can_read')
    i=exchange.nonzero()[0]
    result={'issues':errors,'cue_first':cue,'response_first':answer,'hazard_first':hazard_first,
            'cue_to_response_frames':None if cue is None or answer is None else answer-cue,
            'response_to_hazard_frames':None if answer is None else hazard_first-answer,
            'min_visible_fractions':vis[i].min(axis=0).tolist(),
            'samples':[dict(frame=frames[n],world_gaze_deg=float(world_angle[n]),
                       screen_gaze_deg=float(screen_angle[n]),cue_screen_travel=float(cue_move[n]),
                       hand_chest_body_scaled=float(gap[n]),hand_chest_screen_scaled=float(gap_px[n]))
                       for n in i]}
    if duck is not None:
        standing_height = coords('receiver_eye',3)[:,1]-coords('receiver_foot',3)[:,1]
        image_height = coords('receiver_foot_px',2)[:,1]-coords('receiver_eye_px',2)[:,1]
        neutral_height,neutral_pixels = np.median(standing_height[neutral]),np.median(image_height[neutral])
        if neutral_height<=0 or neutral_pixels<2:
            raise ValueError('need upright neutral eye and foot landmarks in world and screen space')
        drop_world = 1-standing_height/neutral_height
        drop_image = 1-image_height/neutral_pixels
        lowered=(drop_world>=.16)&(drop_image>=.16)
        duck_first=first_sustained(lowered & (vis[:,1]>=.45) & (frame<duck[1]),.08)
        if duck_first is None or duck_first<duck[0]:
            errors.append('no_distinct_duck_after_the_response')
        if duck_first is not None and answer is not None and duck_first-answer<lead:
            errors.append('duck_overlaps_reading_time_for_response')
        at_hazard=frames.index(hazard_first)
        if (duck_first is None or hazard_first-duck_first<lead or not lowered[at_hazard]
                or vis[at_hazard,1]<.45):
            errors.append('recipient_not_visibly_lowered_before_hazard')
        result.update(duck_first=duck_first,duck_to_hazard_frames=
                      None if duck_first is None else hazard_first-duck_first,
                      world_height_drop_at_hazard=float(drop_world[at_hazard]),
                      screen_height_drop_at_hazard=float(drop_image[at_hazard]))
    return result


def choose_reaction_cut(*, previous_last, change_first, settled_first, end,
                        visible, fps, old_hold_s, result_hold_s, preferred=None):
    """Choose a cut on whole frames after an action and before its visible reaction.

    All frame indices share one timeline. previous_last is the last required
    frame of the preceding action; end is exclusive. visible maps frame to
    whether the subject can be seen in the proposed reaction framing. The
    observed pose change and the intended reading times come from the shot.
    Retain a valid preferred edit or use the latest feasible frame.
    """
    frames = (previous_last,change_first,settled_first,end)
    if (any(type(f) is not int or f<0 for f in frames) or
            not change_first < settled_first < end or not math.isfinite(fps) or fps<=0 or
            not all(math.isfinite(t) and t>0 for t in (old_hold_s,result_hold_s)) or
            (preferred is not None and type(preferred) is not int)):
        raise ValueError('invalid reaction timing, framing or hold duration')
    old_frames = math.ceil(old_hold_s*fps)
    result_frames = math.ceil(result_hold_s*fps)
    first,last = previous_last+1,change_first-old_frames
    result = {'selected':None,'first_allowed':None,'last_allowed':None,'issues':[]}
    if first>last:
        result['issues'].append('preceding_action_overlaps_reading_time')
    if settled_first+result_frames>end:
        result['issues'].append('insufficient_time_to_read_result')
    if result['issues']:
        return result
    # A missing frame breaks the continuous view. When it occurs before
    # the latest possible cut, starting later still leaves a valid alternative.
    blocked = [f for f in range(first,settled_first+result_frames) if not visible.get(f,False)]
    if blocked:
        first = max(first,blocked[-1]+1)
    if first>last:
        result['issues'].append('reaction_occluded_or_unobserved')
        return result
    selected = last if preferred is None else min(last,max(first,preferred))
    result.update(selected=selected,first_allowed=first,last_allowed=last)
    return result


def stop_start_view(rows, *, hold, direction, subject_length,
                    require_approach=True, require_start=True):
    """Assess one proposed screen direction, framing and pause before expensive rendering.

    Rows are (seconds, shot ID, subject x, fixed landmark x, signed path metres).
    Image x is in frame widths, or None when occluded/offscreen. Path metres
    increase in the intended travel direction even when the camera sees leftward
    motion. Supply the finite portion of the shot that must communicate the event.
    Thresholds are blocking defaults for a readable pause; they do not judge acting.
    """
    start, end = hold
    if (direction not in (-1, 1) or not math.isfinite(subject_length) or subject_length <= 0
            or not all(map(math.isfinite, hold)) or end <= start or not (require_approach or require_start)):
        raise ValueError('expected an ordered hold, positive subject length and a travel phase')
    if len(rows) < 3:
        raise ValueError('need samples before and after the holding pose')
    for t, shot, subject, landmark, path in rows:
        if shot is None or not math.isfinite(t) or not math.isfinite(path):
            raise ValueError('invalid time, shot or world position')
        if any(x is not None and (not math.isfinite(x) or not 0 <= x <= 1) for x in (subject, landmark)):
            raise ValueError('expected normalized visible coordinates or None')
    dt = [b[0]-a[0] for a,b in zip(rows,rows[1:])]
    if min(dt) <= 0:
        raise ValueError('expected strictly increasing times')
    if max(dt) > .125001:
        raise ValueError('sample at least eight times per second through the event')
    result = {'issues': [], 'measurements': {}}
    issues, measures = result['issues'], result['measurements']
    if any(r[1] != rows[0][1] for r in rows):
        issues.append('cut_within_event')
    if any(r[2] is None or r[3] is None for r in rows):
        issues.append('subject_or_landmark_hidden')
        return result
    if any(min(r[2], r[3], 1-r[2], 1-r[3]) < .02 for r in rows):
        issues.append('subject_or_landmark_on_frame_edge')
    resting = [r for r in rows if start-1e-7 <= r[0] <= end+1e-7]
    if (len(resting) < 2 or resting[0][0]-start > max(dt) or
            end-resting[-1][0] > max(dt) or resting[-1][0]-resting[0][0] < .25-1e-7):
        issues.append('no_sustained_rest')
        return result

    def relative(row):
        return direction*(row[2]-row[3])

    rel = [relative(r) for r in resting]
    path = [r[4] for r in resting]
    measures['hold_seconds'] = resting[-1][0]-resting[0][0]
    measures['hold_drift_screen_widths'] = max(rel)-min(rel)
    measures['hold_drift_subject_lengths'] = (max(path)-min(path))/subject_length
    if measures['hold_drift_screen_widths'] > .015 or measures['hold_drift_subject_lengths'] > .03:
        issues.append('hold_is_moving')
    legs = []
    if require_approach:
        legs.append(('approach', [r for r in rows if r[0] <= resting[0][0]]))
    if require_start:
        legs.append(('start', [r for r in rows if r[0] >= resting[-1][0]]))
    for name, leg in legs:
        # Require more than a sudden one-sample jump into or out of the hold.
        # Split the travelled distance into independently timed middle crossings.
        screen = [relative(r)-relative(leg[0]) for r in leg]
        world = [(r[4]-leg[0][4])/subject_length for r in leg]
        measures[name+'_screen_widths'] = screen[-1]
        measures[name+'_subject_lengths'] = world[-1]
        if screen[-1] < .05 or world[-1] < .16:
            issues.append(name+'_travel_too_small')
            continue
        for values in (screen, world):
            early, late = [next(r[0] for r,v in zip(leg,values) if v >= f*values[-1]) for f in (.15,.85)]
            if late-early < .10-1e-7:
                issues.append(name+'_travel_too_abrupt')
                break
    return result


def choose_blocking_view(view_samples, *, hold, direction=1, subject_length,
                         require_approach=True, require_start=True):
    """Select the camera whose least visible required motion has the most screen travel.

    A rejected layout is never silently selected. When none qualify, enlarge the
    action, move the camera or restage its timing instead of rendering that choice.
    """
    candidates = {name: stop_start_view(rows, hold=hold, direction=direction,
                        subject_length=subject_length, require_approach=require_approach,
                        require_start=require_start) for name,rows in view_samples.items()}
    choices = {}
    for name, candidate in candidates.items():
        if not candidate['issues']:
            choices[name] = min(value for k,value in candidate['measurements'].items()
                                if k in ('approach_screen_widths','start_screen_widths'))
    return {'selected': max(choices,key=choices.get) if choices else None, 'candidates': candidates}


def chase_measurements(rows, *, direction=1, launch_time, body_width):
    """Compare a subject, pace object and fixed landmark from visible ID passes.

    Each row contains seconds, subject and pace screen x (None for fully offscreen),
    landmark screen x, and subject root in metres along travel. Positive direction
    is right, negative is left. Cuts must be separated before calling this function.
    """
    if direction not in (-1, 1) or not math.isfinite(body_width) or body_width <= 0:
        raise ValueError('Expected signed direction and positive body width')
    if len(rows) < 3 or any(b[0] <= a[0] for a,b in zip(rows,rows[1:])):
        raise ValueError('Expected at least three increasing sample times')
    if any(not math.isfinite(float(q)) for row in rows for q in row if q is not None):
        raise ValueError('Non-finite sample coordinate')
    visible = [r for r in rows if r[1] is not None]
    relative = [None if r[1] is None or r[2] is None else direction*(r[1]-r[2]) for r in rows]
    seen = [position for position in relative if position is not None]
    v0, v1, screen = [], [], []
    for a,b in zip(rows,rows[1:]):
        dt = b[0]-a[0]
        v = direction*(b[4]-a[4])/dt/body_width
        if b[0] <= launch_time:
            v0.append(abs(v))
        elif a[0] >= launch_time:
            v1.append(v)
            if None not in (a[1],b[1],a[3],b[3]):
                screen.append(direction*((b[1]-b[3])-(a[1]-a[3]))/dt)
    if not v0 or not v1:
        raise ValueError('Need samples on both sides of launch')
    before = [r[4] for r in rows if r[0] <= launch_time]
    return {'rest_body_widths_s':median(v0), 'preload_body_widths':(max(before)-min(before))/body_width,
            'peak_body_widths_s':max(v1),
            'screen_widths_s_vs_landmark':max(screen, default=None),
            'subject_relative_to_pace': [seen[0],seen[-1]] if seen else None,
            'crossed_pace_in_view':any(a is not None and b is not None and a < 0 <= b
                                       for a,b in zip(relative,relative[1:])),
            'exited_after_motion':bool(visible and rows[-1][1] is None and
                                       direction*(visible[-1][1]-.5) > .32),
            'distance_body_widths':direction*(rows[-1][4]-rows[0][4])/body_width}



def verify_evidence(workspace,evidence,*,required_events):
    """Replay a chase receipt tied to the production cut, source and actual frame cadence.

    Rows come from scene material-ID passes. They cannot independently identify
    a character in previously unseen footage. Use a separate unprompted reading.
    Required events come from the production contract, never the measurement file.
    """
    import json
    from pathlib import Path
    import subprocess
    from tools.story_review import _verified
    from tools.prop_transfer import _verify_image_times
    try:
        root=Path(workspace).resolve()
        if evidence.get('kind')!='screen_motion' or not evidence.get('beat_id'):
            raise ValueError('expected a named screen-motion receipt')
        events=set(required_events)
        if not events or events-{'acceleration','overtake','exit','stop','start'}:
            raise ValueError('unrecognized or empty motion requirement')
        for name in ('source','video','track'):
            _verified(root,evidence[name])
        track=json.loads((root/evidence['track']['path']).read_text(encoding='utf8'))
        if any(track[k+'_sha256'] != evidence[k]['sha256'] for k in ('source','video')) or track['beat_id']!=evidence['beat_id']:
            raise ValueError('track belongs to a different source, video or beat')
        span=evidence['interval_s']
        def bind_times(rows):
            times=[r[0] for r in rows]
            if len(span)!=2 or abs(times[0]-span[0])>1e-7 or abs(times[-1]-span[1])>1e-7:
                raise ValueError('screen measurements must span the declared interval')
            _verify_image_times(root/evidence['video']['path'],times,span,track['fps'])
        phases=events & {'stop','start'}
        issues=[]
        if phases:
            staged=track['staging_samples']
            bind_times(staged)
            report=stop_start_view(staged, hold=track['hold_s'],direction=track['direction'],
                    subject_length=track['subject_length_m'],require_approach='stop' in phases,
                    require_start='start' in phases)
            issues.extend('screen motion: '+s for s in report['issues'])
        chase=events-phases
        if not chase:
            return issues
        rows=track['samples']
        bind_times(rows)
        if any(len(r)!=5 or any(x is not None and not 0<=x<=1 for x in r[1:4]) for r in rows):
            raise ValueError('invalid material visibility measurement')
        m=chase_measurements(rows,direction=track['direction'],launch_time=track['launch_time'],body_width=track['body_width_m'])
        bounds=track['final_subject_extent_x']
        if len(bounds)!=2 or not all(math.isfinite(x) for x in bounds) or bounds[0]>bounds[1]:
            raise ValueError('invalid projected terminal mesh extent')
        out=bounds[0]>=1 if track['direction']==1 else bounds[1]<=0
        observed={'overtake':m['crossed_pace_in_view'],
                  'exit':m['exited_after_motion'] and out,
                  'acceleration':m['peak_body_widths_s']>max(.1,2*m['rest_body_widths_s'])
                                 and m['distance_body_widths']>1 and (m['screen_widths_s_vs_landmark'] or 0)>.10}
        return issues+[f'screen motion: requested {key} not observed on this track' for key in sorted(chase) if not observed[key]]
    except (OSError,KeyError,ValueError,TypeError,IndexError,OverflowError,subprocess.SubprocessError) as exc:
        return [f'invalid screen motion evidence: {exc}']

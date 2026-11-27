"""Pose the native skinned Kunkka rig for a short collar adjustment in Y-up space."""
import math
from dataclasses import replace

import numpy as np

if __package__:
    from .costume_contact_mesh import Rig
else:
    from costume_contact_mesh import Rig


def _unit(v):
    return v / max(1e-12, np.linalg.norm(v))


def _rotation(axis, angle):
    x, y, z = _unit(np.asarray(axis, dtype=float))
    skew = np.array([[0, -z, y], [z, 0, -x], [-y, x, 0]])
    return np.eye(3) + math.sin(angle) * skew + (1 - math.cos(angle)) * (skew @ skew)


def _aim(a, b, amount=1):
    a, b = _unit(a), _unit(b)
    axis = np.cross(a, b)
    if np.linalg.norm(axis) < 1e-8:
        if a @ b > 0:
            return np.eye(3)
        axis = np.cross(a, np.eye(3)[np.argmin(abs(a))])
    return _rotation(axis, math.acos(np.clip(a @ b, -1, 1)) * amount)


def _partial_turn(rotation, weight, toward):
    if weight >= 1:
        return rotation
    angle = math.acos(np.clip((np.trace(rotation)-1)/2, -1, 1))
    skew = rotation - rotation.T
    axis = np.array([skew[2,1], skew[0,2], skew[1,0]])
    if np.linalg.norm(axis) < 1e-7:
        if angle < .01:
            return np.eye(3)
        _, vectors = np.linalg.eigh((rotation+rotation.T)/2)
        axis = vectors[:,-1]
    # The authored roll crosses 180 degrees on the way in and out. Choose
    # the same quaternion hemisphere along both halves of the trajectory.
    if axis @ toward < 0:
        angle -= 2*math.pi
    return _rotation(axis, angle*weight)


def _ease(f, start, stop):
    u = float(np.clip((f-start) / (stop-start), 0, 1))
    return u*u*(3-2*u)


def _distances(points, triangles):
    """Unsigned point-to-triangle distances, including edges and degenerate faces."""
    a, b, c = triangles[:, 0], triangles[:, 1], triangles[:, 2]
    points = points[:, None, :]
    normal = np.cross(b-a, c-a)
    n2 = np.maximum(1e-20, (normal*normal).sum(-1))
    height = ((points-a)*normal).sum(-1)
    projected = points - (height/n2)[..., None]*normal
    inside = np.ones(projected.shape[:2], dtype=bool)
    best = np.full(projected.shape[:2], np.inf)
    for start, end in ((a,b), (b,c), (c,a)):
        edge = end-start
        inside &= (np.cross(edge, projected-start)*normal).sum(-1) >= -1e-12
        t = ((points-start)*edge).sum(-1) / np.maximum((edge*edge).sum(-1), 1e-20)
        delta = points-start - np.clip(t, 0, 1)[..., None]*edge
        best = np.minimum(best, (delta*delta).sum(-1))
    return np.sqrt(np.maximum(0, np.where(inside & (n2>1e-18), height*height/n2, best)))


def _surface_normals(pos, faces, original_pos, original_normals):
    # Update the authored split normals by the change in local geometric normal.
    def vertex_normals(verts):
        v = verts[faces]
        area = np.cross(v[:, 1]-v[:, 0], v[:, 2]-v[:, 0])
        around = np.zeros_like(verts)
        for corner in faces.T:
            np.add.at(around, corner, area)
        return around / np.maximum(1e-10, np.linalg.norm(around, axis=1, keepdims=True))
    before, after = vertex_normals(original_pos), vertex_normals(pos)
    axis = np.cross(before, after)
    dot = np.clip((before*after).sum(1), -.999, 1)
    turned = original_normals + np.cross(axis, original_normals)
    turned += np.cross(axis, np.cross(axis, original_normals)) / (1+dot[:, None])
    return turned / np.maximum(1e-10, np.linalg.norm(turned, axis=1, keepdims=True))


def _crossing_count(first, second):
    """Non-coplanar triangle intersections after broad phase bounds rejection."""
    candidates = np.all((first.min(1)[:,None] <= second.max(1)) &
                        (first.max(1)[:,None] >= second.min(1)), axis=-1)
    a, b = np.where(candidates)
    if not len(a):
        return 0

    def edges_pierce(source, target):
        normal = np.cross(target[:,1]-target[:,0], target[:,2]-target[:,0])
        hit = np.zeros(len(source), bool)
        for corner in range(3):
            origin = source[:,corner]
            edge = source[:,(corner+1)%3]-origin
            denom = (edge*normal).sum(-1)
            valid = abs(denom)>1e-11
            t = ((target[:,0]-origin)*normal).sum(-1) / np.where(valid,denom,1)
            point = origin + t[:,None]*edge
            inside = valid & (t>0) & (t<1)
            for k in range(3):
                cross = np.cross(target[:,(k+1)%3]-target[:,k], point-target[:,k])
                inside &= (cross*normal).sum(-1) >= 0
            hit |= inside
        return hit
    return int(np.count_nonzero(edges_pierce(first[a],second[b]) | edges_pierce(second[b],first[a])))


def _connected_surface(part, seed):
    """Follow triangle adjacency across duplicated positions at UV seams."""
    _, ids = np.unique(part.positions.round(5), axis=0, return_inverse=True)
    adjacency = [set() for _ in range(ids.max()+1)]
    for a,b,c in ids[part.faces]:
        adjacency[a].update((b,c))
        adjacency[b].update((a,c))
        adjacency[c].update((a,b))
    selected = {ids[seed]}
    stack = list(selected)
    while stack:
        fresh = adjacency[stack.pop()] - selected
        stack.extend(fresh)
        selected.update(fresh)
    return np.isin(ids, list(selected))


def _open_boundary(part, mask):
    _, ids = np.unique(part.positions.round(5), axis=0, return_inverse=True)
    tri = ids[part.faces[mask[part.faces].all(1)]]
    edges = np.sort(np.concatenate([tri[:,[0,1]],tri[:,[1,2]],tri[:,[2,0]]]),axis=1)
    edges, count = np.unique(edges,axis=0,return_counts=True)
    return np.isin(ids,np.unique(edges[count==1]))


class CostumeContact:
    """36 frames at 24 fps. Outputs are normalized to a two-metre character."""
    fps = 24
    frames = 36

    def __init__(self, models_dir=None):
        self.rig = rig = Rig(models_dir)
        self.index = rig.index
        self.rest = rig.local()
        self.stance = rig.local('portrait_idle', .04)
        # The native idle shifts weight onto one leg and opens the free arm.
        # Its weapon grip is unsuitable for the reaching hand.
        for name in self.index:
            if name.endswith('_R') and name.startswith(('thumb_', 'index_', 'ring_')):
                i = self.index[name]
                self.stance[i] = self.rest[i]
        w = rig.world(self.stance)
        right = w[self.index['bicep_L'], :3, 3] - w[self.index['bicep_R'], :3, 3]
        self.align = _rotation([0, 1, 0], math.atan2(right[2], right[0]))
        self.across, self.up, self.front = self.align
        all_points = np.vstack([rig.skin(p, w)[0] for p in rig.parts.values()])
        foot = all_points[:, 1].min()
        self.scale = 2 / (all_points[:, 1].max()-foot)
        root = w[self.index['root'], :3, 3]
        self.origin = np.array([root[0], foot, root[2]])

        hand = rig.parts['hands']
        self.tip = hand.weight('index_2_R') > .6
        fingertip = np.flatnonzero(self.tip)
        self.pad = fingertip[np.argmax(hand.positions[fingertip,2])]
        self.bare = _connected_surface(hand, np.flatnonzero(self.tip)[0])
        self.cuff = (hand.positions[:,0]<0) & ~self.bare
        self.wrist_boundary = _open_boundary(hand,self.bare)
        self.white_rim = self.cuff & ((hand.uv[:,1]%1)>.935)
        # The native accessory has two disconnected shells. Elbow weights
        # painted into the knuckles tear the bare surface on wrist flexion.
        # Keep digit weights and let the wrist carry the palm.
        groups = hand.joints.copy()
        groups[(groups==self.index['elbow_R']) & self.bare[:,None]] = self.index['wrist_R']
        hand = replace(hand, joints=groups)
        self.hand = hand
        self.initial_hand, self.initial_hand_normals = rig.skin(hand,w)
        self.initial_elbow = w[self.index['elbow_R']]
        elbow, wrist = [w[self.index[n],:3,3] for n in ('elbow_R','wrist_R')]
        axis = _unit(wrist-elbow)
        along = (self.initial_hand-wrist) @ axis
        self.forearm_axis = axis
        self.cuff_flex = np.clip((along+.30)/.39,0,1)
        self.cuff_flex = self.cuff_flex**2 * (3-2*self.cuff_flex)
        self.cuff_retract = np.maximum(0, along + .16)[:,None]*axis*.78
        self.cuff_retract[~self.cuff] = 0
        self.fingers = sum((hand.weight(name) for name in self.index
                            if name.endswith('_R') and name.startswith(('thumb_', 'index_', 'ring_')))) > .45
        right = sum(hand.weight(name) for name in self.index if name.endswith('_R'))
        self.reaching_hand_faces = hand.faces[np.all(right[hand.faces]>.5, axis=1)]
        coat = rig.parts['shoulders']
        v = coat.positions
        # Position in the extracted bind geometry selects the golden edge on
        # the character's right lapel. UV seams can duplicate a vertex.
        self.anchor = np.argmin(np.linalg.norm(v-[-.29, 3.83, .40], axis=1))
        self.field = np.exp(-np.sum(((v-v[self.anchor])/[.32, .34, .35])**2, axis=1))
        self.shoulder_weight = np.clip((-.41-v[:,0])/.43, 0, 1) * np.clip((v[:,1]-3.18)/.30, 0, 1)
        self.collar = self.field > .14
        self.patch = np.all(self.collar[coat.faces], axis=1)
        body = rig.parts['body']
        x, y, z = body.positions.T
        # The beard is painted on the face island of the body, not on the
        # detached hair mesh. Fade at the jaw and cheeks to retain attachments.
        head = _connected_surface(body, np.argmax(y))
        self.beard = head & (y<4.045) & (z>.095)
        self.beard_weight = self.beard * np.clip((4.055-y)/.25,0,1) * np.clip((z-.13)/.23,0,1)
        self.beard_fit_weight = head*np.exp(-np.sum(((body.positions-[-.25,3.88,.15])/[.16,.20,.23])**2,axis=1))
        self.masks = {'hands': {'index_pad': self.tip, 'right_fingers': self.fingers,
                                'right_palm':self.bare, 'right_cuff':self.cuff},
                      'shoulders': {'collar': self.collar}, 'body': {'beard': self.beard}}

    def _rotate(self, local, name, rotation):
        i = self.index[name]
        w = self.rig.world(local)
        parent = w[self.rig.parents[i], :3, :3]
        local[i,:3,:3] = np.linalg.solve(parent, rotation @ w[i,:3,:3])

    def _ik(self, local, names, goal, pole):
        w = self.rig.world(local)
        top, mid, end = [w[self.index[n],:3,3] for n in names]
        length1, length2 = np.linalg.norm(mid-top), np.linalg.norm(end-mid)
        axis = _unit(goal-top)
        d = np.clip(np.linalg.norm(goal-top), abs(length1-length2)+1e-5, length1+length2-1e-5)
        along = (length1**2-length2**2+d**2)/(2*d)
        side = _unit(pole-top-axis*((pole-top)@axis))
        elbow = top + along*axis + math.sqrt(max(0, length1**2-along**2))*side
        self._rotate(local, names[0], _aim(mid-top, elbow-top))
        w = self.rig.world(local)
        mid, end = [w[self.index[n],:3,3] for n in names[1:]]
        self._rotate(local, names[1], _aim(end-mid, goal-mid))

    def frame(self, frame, variant='follow', look_to_port=False):
        if not (1 <= frame <= self.frames) or variant not in ('base','follow'):
            raise ValueError('Expected frame 1..36 and variant base or follow')
        engage = _ease(frame,4,17) * (1-_ease(frame,25,36))
        pull = _ease(frame,17,22) * (1-_ease(frame,24,30))
        lean = _ease(frame,2,15) * (1-.78*_ease(frame,25,36))
        glance = _ease(frame,1,11) * (1-_ease(frame,22,34))
        local = self.stance.copy()
        start = self.rig.world(local)
        # Transfer the pelvis towards the supporting leg, then solve both
        # ankle targets back to their starting transforms.
        i = self.index['root']
        local[i,:3,3] += np.linalg.solve(start[self.rig.parents[i],:3,:3],
                                         lean*(-.085*self.across - .025*self.up))
        for side in ('R','L'):
            names = [name+'_'+side for name in ('thigh','knee','ankle')]
            knee, ankle = [start[self.index[n],:3,3] for n in names[1:]]
            self._ik(local, names, ankle, knee)
            w = self.rig.world(local)
            a = self.index[names[-1]]
            self._rotate(local, names[-1], start[a,:3,:3] @ np.linalg.inv(w[a,:3,:3]))
        self._rotate(local, 'spine2', _rotation(self.front, -.055*lean))
        self._rotate(local, 'spine3', _rotation(self.up, -.075*lean))
        self._rotate(local, 'neck1', _rotation(self.across, .10*glance))
        look = -.40 if look_to_port else -.11
        self._rotate(local, 'head', _rotation(self.up, look*glance + .08*_ease(frame,24,36)))
        clavicle_turn = _rotation(self.front, -.14*engage) @ _rotation(self.up,.13*engage)
        self._rotate(local, 'clavicle_R', clavicle_turn)
        w = self.rig.world(local)
        coat = self.rig.parts['shoulders']
        collar_positions, _ = self.rig.skin(coat,w)
        anchor = collar_positions[self.anchor]
        warp = pull * (-.08*self.across - .045*self.up + .12*self.front)
        target = anchor + warp

        wrist_i = self.index['wrist_R']
        elbow_i = self.index['elbow_R']
        wrist = w[wrist_i,:3,3]
        used_hand, _ = self.rig.skin(self.hand, w)
        tip_center = used_hand[self.tip].mean(0)
        # Steer the fingertip up and inward. Back the wrist away from the
        # surface, leaving the forearm and remaining fingers in front.
        direction = _unit(.60*self.across + .50*self.up - .80*self.front)
        palm_turn = _rotation(direction, math.radians(25)*engage) @ _aim(tip_center-wrist, direction, engage)
        surface_n = _unit(-.48*self.across + .32*self.up + .82*self.front)
        hypothetical_hand = (used_hand-wrist) @ palm_turn.T
        pad = self.pad
        goal_wrist = (1-engage)*wrist + engage*(target + .006*surface_n - hypothetical_hand[pad])
        # The initial swing clears the torso before the inward approach.
        arc = math.sin(math.pi*engage)
        goal_wrist += arc*(.53*self.front - .24*self.across + .03*self.up)
        shoulder = w[self.index['bicep_R'],:3,3]
        pole = (1-engage)*w[elbow_i,:3,3] + engage*(shoulder-.9*self.across-.3*self.up+1.1*self.front)
        self._ik(local, ('bicep_R','elbow_R','wrist_R'), goal_wrist, pole)
        arm_world = self.rig.world(local)
        desired_wrist = palm_turn @ w[wrist_i,:3,:3]
        wrist_adjust = desired_wrist @ np.linalg.inv(arm_world[wrist_i,:3,:3])
        # Let the arm lead during the arc. Turning the wrist to its final
        # contact orientation early folds the fingers through the flared cuff.
        self._rotate(local, 'wrist_R', _partial_turn(wrist_adjust, engage**4, -self.across))
        w = self.rig.world(local)

        meshes = {}
        secondary = (_ease(frame,15,22) * (1-_ease(frame,25,34))) if variant=='follow' else 0
        beard_offset = secondary * (-.016*self.across + .026*self.up + .015*self.front)
        # Native portrait idle already cuts the side of the beard into the
        # inside wall of the lapel. Fit the cheek-side tuft before the tug.
        beard_fit = (.025*self.across+.008*self.up+.006*self.front)/self.scale
        # The original plate relies heavily on chest weights. Follow a small
        # part of the clavicle lift on its outer rim, tapering to zero at the lapel.
        pivot = w[self.index['clavicle_R'],:3,3]
        carried = (collar_positions-pivot) @ clavicle_turn.T + pivot - collar_positions
        shoulder_offset = .28*self.shoulder_weight[:,None]*carried
        for name, part in self.rig.parts.items():
            positions, normals = self.rig.skin(self.hand if name=='hands' else part, w)
            if name=='hands':
                # The flared white cuff wraps the forearm. Move the rim back
                # towards the joint during flexion so the palm clears the sleeve.
                cuff_matrix = w[elbow_i] @ np.linalg.inv(self.initial_elbow)
                fitted = self.initial_hand - (.55+.45*engage)*self.cuff_retract
                rotated = fitted @ cuff_matrix[:3,:3].T + cuff_matrix[:3,3]
                # Fit the distal opening to the actual open seam of the palm.
                # Collapsing only the length of a rigid forearm tube exposes
                # its empty cap when the wrist turns.
                seam = positions[self.wrist_boundary].mean(0)
                palm_axis = _unit(positions[self.tip].mean(0)-seam)
                rim = rotated[self.white_rim].mean(0)
                rim_turn = _aim(cuff_matrix[:3,:3]@self.forearm_axis, palm_axis, .80)
                centred = (rotated-rim) @ rim_turn.T
                axial = (centred@palm_axis)[:,None]*palm_axis
                narrowed = axial + .70*(centred-axial)
                fitted_rim = seam + .055*palm_axis + narrowed
                carried = rotated + (engage**2*self.cuff_flex[:,None])*(fitted_rim-rotated)
                fitted_normals = self.initial_hand_normals @ cuff_matrix[:3,:3].T
                initial = self.initial_hand @ cuff_matrix[:3,:3].T + cuff_matrix[:3,3]
                normals[self.cuff] = _surface_normals(carried,part.faces,initial,fitted_normals)[self.cuff]
                positions[self.cuff] = carried[self.cuff]
            if variant=='follow' and name in ('body','shoulders'):
                offset = (self.field[:,None]*warp + shoulder_offset if name=='shoulders'
                          else self.beard_weight[:,None]*beard_offset + self.beard_fit_weight[:,None]*beard_fit)
                changed = positions + offset
                normals = _surface_normals(changed, part.faces, positions, normals)
                positions = changed
            meshes[name] = dict(positions=(positions-self.origin) @ self.align.T * self.scale,
                                normals=normals @ self.align.T, uv=part.uv,
                                texture=part.texture, triangles=part.faces, faces=part.faces,
                                masks=self.masks.get(name, {}), **part.surface)
        hand_pos = meshes['hands']['positions']
        cloth = meshes['shoulders']['positions']
        patch_triangles = cloth[coat.faces[self.patch]]
        gap = _distances(hand_pos[self.tip], patch_triangles).min()
        beard_triangles = self.rig.parts['body'].faces
        beard_triangles = beard_triangles[np.all(self.beard[beard_triangles],axis=1)]
        beard_gap = _distances(hand_pos[self.fingers], meshes['body']['positions'][beard_triangles]).min()
        hand_triangles = hand_pos[self.reaching_hand_faces]
        beard_surface = meshes['body']['positions'][beard_triangles]
        bones = {name:(w[i,:3,3]-self.origin) @ self.align.T*self.scale for name,i in self.index.items()}
        metrics = dict(index_collar_gap_m=float(gap), finger_beard_gap_m=float(beard_gap),
                       cuff_fingers_triangle_crossings=_crossing_count(
                           hand_pos[self.hand.faces[self.cuff[self.hand.faces].all(1)]],
                           hand_pos[self.hand.faces[self.fingers[self.hand.faces].all(1)]]),
                       hand_shoulders_triangle_crossings=_crossing_count(hand_triangles, cloth[coat.faces]),
                       hand_beard_triangle_crossings=_crossing_count(hand_triangles, beard_surface),
                       beard_shoulders_triangle_crossings=_crossing_count(beard_surface, cloth[coat.faces]),
                       index_to_lapel_landmark_m=float(np.linalg.norm(hand_pos[pad]-cloth[self.anchor])),
                       collar_follow_m=float(np.linalg.norm(warp)*self.scale) if variant=='follow' else 0.,
                       shoulder_follow_m=float(np.linalg.norm(shoulder_offset, axis=1).max()*self.scale) if variant=='follow' else 0.,
                       beard_follow_m=float(np.linalg.norm(beard_offset)*self.scale),
                       collar_point=cloth[self.anchor].tolist(), index_point=hand_pos[pad].tolist(),
                       frame=frame, variant=variant)
        return dict(meshes=meshes, bones=bones, metrics=metrics)


def measure(shot, variant, port):
    reference = shot.frame(1, variant, port)
    feet = reference['meshes']['feet']['positions']
    sole = feet[:,1] <= feet[:,1].min()+.04
    rows = []
    previous = None
    for f in np.arange(1,shot.frames+.01,.25):
        pose = shot.frame(float(f),variant,port)
        row = pose['metrics']
        row['ankle_drift_m'] = max(float(np.linalg.norm(pose['bones'][name]-reference['bones'][name]))
                                   for name in ('ankle_R','ankle_L'))
        row['sole_drift_m'] = float(np.linalg.norm(pose['meshes']['feet']['positions'][sole]-feet[sole],
                                                    axis=1).max())
        row['pelvis_shift_m'] = float(np.linalg.norm(pose['bones']['root']-reference['bones']['root']))
        hand = pose['meshes']['hands']['positions'][shot.bare]
        row['hand_vertex_travel_m'] = 0 if previous is None else float(np.linalg.norm(hand-previous,axis=1).max())
        previous = hand
        rows.append(row)
    hold = [row for row in rows if 17<=row['frame']<=25]
    maxima = {k:max(row[k] for row in rows) for k in rows[0]
              if k.endswith('_crossings') or k in ('ankle_drift_m','sole_drift_m','pelvis_shift_m',
                                                   'shoulder_follow_m','collar_follow_m','beard_follow_m',
                                                   'hand_vertex_travel_m')}
    return dict(variant=variant,look_to_port=port,samples=len(rows),maxima=maxima,
                hold_min_gap_m=min(r['index_collar_gap_m'] for r in hold),
                hold_max_gap_m=max(r['index_collar_gap_m'] for r in hold),
                hand_beard_minimum_m=min(r['finger_beard_gap_m'] for r in rows),
                rows=rows)


if __name__ == '__main__':
    import argparse
    import json
    from pathlib import Path

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--models',type=Path)
    parser.add_argument('--report',type=Path,required=True)
    args = parser.parse_args()
    trial = CostumeContact(args.models)
    checks = [measure(trial,variant,port) for variant,port in
              [('base',False),('follow',False),('follow',True)]]
    report = dict(schema_version=1,frames=36,fps=24,step_frames=.25,hold_frames=[17,25],
                  units='metres after two-metre normalization of the opening stance',
                  method='Index pad vertex samples to actual lapel triangles. Crossings count noncoplanar triangle pairs; subframe samples are discrete.',
                  regions={'hand':'entire reaching hand accessory including forearm cuff, with right-side weights >0.5 on each triangle corner',
                           'fingers':'all vertices of a triangle have more than 0.45 combined right finger joint weight',
                           'beard':'connected head surface below y=4.045 and in front of z=0.095 in native bind space',
                           'shoulders':'entire shoulder garment including the collar',
                           'sole':'initial shoe vertices within four centimetres of the lowest shoe vertex'},
                  limits='Cloth and beard responses are authored correctives. Intersections outside the listed groups, coplanar overlap, and times between samples are untested. Measurements do not rate acting, silhouettes or materials.',
                  results=checks)
    args.report.parent.mkdir(parents=True,exist_ok=True)
    tmp = args.report.with_suffix(args.report.suffix+'.tmp')
    tmp.write_text(json.dumps(report,ensure_ascii=False,allow_nan=False,indent=2),encoding='utf-8')
    tmp.replace(args.report)
    print(json.dumps([{k:v for k,v in run.items() if k!='rows'} for run in checks],indent=2))

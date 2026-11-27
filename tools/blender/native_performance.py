"""Play one native action on its existing rig/face slots at a shared clip time.

Pass the actual animated IDs, e.g. [rig, mesh.data.shape_keys]. Bindings are
recovered from their current action or imported NLA stashes, never slot order.
The helper changes animation bindings only; it does not save or render a scene.
"""
import math


_TRACK = 'Admiral8 native performance'


def apply_native_performance(owners, action_name, *, source_fps=30,
                             target_fps=24, source_start=0,
                             source_end=None, start_frame=1, cue=None, blend_in=0):
    """Return the shared target interval after binding each owner's native slot.

    At target ``start_frame`` the action evaluates at ``source_start``.
    One target-frame step advances ``source_fps / target_fps`` source frames.
    Fractional source and target frames are supported. Existing stashes remain
    intact and muted; only this helper's dedicated track is replaced on reuse.
    The caller owns scene FPS and timeline bounds.
    """
    owners = list(owners)
    if not owners or any(owner is None for owner in owners):
        raise ValueError('Provide the animated rig and face IDs explicitly')
    if len({owner.as_pointer() for owner in owners}) != len(owners):
        raise ValueError('Animated owners must be unique')
    if cue is not None and (not isinstance(cue, str) or not cue.strip()):
        raise ValueError('A native cue needs a nonempty identifier')
    values = [source_fps, target_fps, source_start, start_frame, blend_in]
    if source_end is not None:
        values.append(source_end)
    if not all(math.isfinite(float(value)) for value in values):
        raise ValueError('Timing values must be finite')
    if source_fps <= 0 or target_fps <= 0:
        raise ValueError('Frame rates must be positive')

    # Resolve and validate every owner before changing any animation data.
    bindings = []
    for owner in owners:
        ad = owner.animation_data
        matches = []
        if ad:
            for track in ad.nla_tracks:
                for strip in track.strips:
                    if strip.action and (track.name == action_name or
                                         strip.action.name == action_name):
                        matches.append((strip.action, strip.action_slot))
            if ad.action and ad.action.name == action_name:
                matches.append((ad.action, ad.action_slot))
        if not matches:
            raise ValueError(f'{owner.name}: native action {action_name!r} not found')
        distinct = {(action.as_pointer(), slot.handle if slot else None)
                    for action, slot in matches}
        if len(distinct) != 1:
            raise ValueError(f'{owner.name}: ambiguous native action binding')
        action, slot = matches[0]
        if slot is None:
            raise ValueError(f'{owner.name}: native action has no bound slot')
        bindings.append((owner, ad, action, slot))

    lower = max(float(action.frame_range[0]) for _, _, action, _ in bindings)
    upper = min(float(action.frame_range[1]) for _, _, action, _ in bindings)
    end = upper if source_end is None else float(source_end)
    if source_start < lower - 1e-4 or end > upper + 1e-4 or end <= source_start:
        raise ValueError(f'Source interval must be inside [{lower}, {upper}] and nonempty')
    source_start = max(lower, float(source_start))
    end = min(upper, end)
    scale = float(target_fps) / float(source_fps)
    target_end = float(start_frame) + (end - float(source_start)) * scale
    if target_end - start_frame < 1:
        raise ValueError('The NLA clip must span at least one target frame')
    if not 0 <= blend_in < target_end-start_frame:
        raise ValueError('Blend-in must be shorter than the clip')

    strips = []
    track_name = _TRACK if cue is None else f'{_TRACK} | {cue}'
    for owner, ad, action, slot in bindings:
        ad.action = None
        ad.use_nla = True
        for track in ad.nla_tracks:
            # An independently timed cue can overlap or follow earlier cues.
            if cue is None or not track.name.startswith(_TRACK+' | '):
                track.mute = True
            track.is_solo = False
        track = ad.nla_tracks.get(track_name)
        if track is None:
            track = ad.nla_tracks.new()
            track.name = track_name
        for strip in list(track.strips):
            track.strips.remove(strip)
        # new() takes an integer; assign the real floating start afterward.
        strip = track.strips.new(action_name, math.floor(start_frame), action)
        strip.action_slot = slot
        strip.use_sync_length = False
        strip.blend_type = 'REPLACE'
        strip.extrapolation = 'NOTHING'
        strip.blend_in = strip.blend_out = 0
        strip.influence = 1
        track.mute = False
        strips.append(strip)
    # A newly slotted strip can initially have an empty 0..1 range. Expand
    # its end before setting a fractional start, or Blender clamps the start.
    for strip in strips:
        strip.action_frame_end = end
        strip.action_frame_start = float(source_start)
        strip.frame_start = float(start_frame)
        strip.scale = scale
        strip.blend_in = blend_in
    return {'frame_start': float(start_frame), 'frame_end': target_end,
            'source_start': float(source_start), 'source_end': end,
            'source_fps': float(source_fps), 'target_fps': float(target_fps),
            'owners': [owner.name for owner in owners]}

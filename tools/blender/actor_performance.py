"""World-space acting helpers recovered from the Garage-v4 production.

Compute changes from the actor's existing pose before writing animation keys.
All goal positions and rotation axes are world-space.
"""
import math
from mathutils import Matrix, Quaternion, Vector

UP=Vector((0,0,1))
I=Matrix.Identity(4)

def smooth(t):
    t=min(1.,max(0.,t))
    return t*t*(3-2*t)

def rotate(axis, degrees):
    return Quaternion(axis, math.radians(degrees))

class Performance:
    """Incremental forward kinematics, with world targets for planted and gesturing hands."""
    def __init__(self,rig):
        self.rig=rig
        self.carry={}
        self.keys={}
        self.original={}

    def baseline(self,name):
        if name not in self.original:
            self.original[name]=self.rig.matrix_world@self.rig.pose.bones[name].matrix
        return self.original[name]

    def before(self,name):
        parent=self.rig.pose.bones[name].parent
        while parent:
            if parent.name in self.carry:return self.carry[parent.name]
            parent=parent.parent
        return I

    def matrix(self,name):
        return self.carry.get(name,self.before(name))@self.baseline(name)

    def turn(self,name,q):
        parent=self.before(name)
        basis=parent@self.baseline(name)
        pivot=basis.translation
        ray=basis.to_quaternion()
        local=self.rig.pose.bones[name].rotation_quaternion
        self.keys[name]=(local@ray.inverted()@q@ray).normalized()
        self.carry[name]=Matrix.Translation(pivot)@q.to_matrix().to_4x4()@Matrix.Translation(-pivot)@parent

    def arm(self,side,goal,orient,twist=Quaternion()):
        upper,lower,hand=[n+'_'+side for n in ('bicep','elbow','wrist')]
        shoulder,joint,tip=[self.matrix(n).translation for n in (upper,lower,hand)]
        u=goal-shoulder
        a,b=(joint-shoulder).length,(tip-joint).length
        if u.length<.01:return
        axis=u.normalized()
        d=max(abs(a-b)+.005,min(u.length,a+b-.010))
        pole=joint-shoulder-axis*(joint-shoulder).dot(axis)
        if pole.length<.001:return
        x=(a*a-b*b+d*d)/(2*d)
        hinge=shoulder+axis*x+pole.normalized()*math.sqrt(max(0.,a*a-x*x))
        self.turn(upper,(joint-shoulder).rotation_difference(hinge-shoulder))
        joint,tip=[self.matrix(n).translation for n in (lower,hand)]
        self.turn(lower,(tip-joint).rotation_difference(shoulder+axis*d-joint))
        orientation=self.matrix(hand).to_quaternion()
        self.turn(hand,twist@orient@orientation.inverted())

    def trunk(self,sections,head,forward,pitch,roll,yaw,head_pitch,head_roll,head_yaw):
        lateral=UP.cross(forward).normalized()
        for name,fraction in sections:
            self.turn(name,rotate(UP,yaw*fraction)@rotate(forward,roll*fraction)@rotate(lateral,pitch*fraction))
        # The neck counterturns the broad shoulder action. The facial axis
        # can follow the partner whenever the torso turns toward the bay.
        for name,fraction in head:
            self.turn(name,rotate(UP,(head_yaw-yaw)*fraction)@rotate(forward,(head_roll-roll)*fraction)@rotate(lateral,(head_pitch-pitch)*fraction))


def hinge(shoulder,joint,wrist,goal,pole):
    front=(goal-shoulder).normalized()
    upper=(joint-shoulder).length;lower=(wrist-joint).length
    reach=min(upper+lower-.008,max(abs(upper-lower)+.015,(goal-shoulder).length))
    center=(upper*upper-lower*lower+reach*reach)/(2*reach)
    radial=pole-front*front.dot(pole)
    if radial.length<.00001:
        radial=(joint-shoulder)-front*(joint-shoulder).dot(front)
    return shoulder+front*center+radial.normalized()*math.sqrt(max(0.,upper*upper-center*center)),shoulder+front*reach

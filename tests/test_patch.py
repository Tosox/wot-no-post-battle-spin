# Runs the hull brake against a stand-in for the game's filter: python tests/test_patch.py
from __future__ import print_function

import math
import os
import sys
import types

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', 'src'))


class Vector3(tuple):
    def __new__(cls, v):
        return tuple.__new__(cls, v)

    def __add__(self, other):
        return Vector3(a + b for a, b in zip(self, other))

    def __sub__(self, other):
        return Vector3(a - b for a, b in zip(self, other))

    def __mul__(self, factor):
        return Vector3(a * factor for a in self)

    length = property(lambda self: math.sqrt(sum(a * a for a in self)))


class Matrix(object):
    """Rotation part of the game's Math.Matrix (row vectors)"""

    def __init__(self, other=None):
        self.m = [row[:] for row in other.m] if other else [[1.0, 0.0, 0.0], [0.0, 1.0, 0.0], [0.0, 0.0, 1.0]]

    @staticmethod
    def _mul(a, b):
        return [[sum(a[i][k] * b[k][j] for k in range(3)) for j in range(3)] for i in range(3)]

    def setRotateY(self, a):
        self.m = [[math.cos(a), 0.0, -math.sin(a)], [0.0, 1.0, 0.0], [math.sin(a), 0.0, math.cos(a)]]

    def setRotateYPR(self, ypr):
        yaw, p, r = ypr
        self.setRotateY(yaw)
        rx = [[1.0, 0.0, 0.0], [0.0, math.cos(p), math.sin(p)], [0.0, -math.sin(p), math.cos(p)]]
        rz = [[math.cos(r), math.sin(r), 0.0], [-math.sin(r), math.cos(r), 0.0], [0.0, 0.0, 1.0]]
        self.m = self._mul(self._mul(rz, rx), self.m)

    def invert(self):
        self.m = [list(row) for row in zip(*self.m)]

    def preMultiply(self, other):
        self.m = self._mul(other.m, self.m)

    def postMultiply(self, other):
        self.m = self._mul(self.m, other.m)

    def applyVector(self, v):
        return Vector3(sum(v[k] * self.m[k][j] for k in range(3)) for j in range(3))

    yaw = property(lambda self: math.atan2(self.m[2][0], self.m[2][2]))
    pitch = property(lambda self: -math.asin(max(-1.0, min(1.0, self.m[2][1]))))
    roll = property(lambda self: math.atan2(self.m[0][1], self.m[1][1]))
    up = property(lambda self: self.m[1])


class Filter(object):
    """Mirrors WGEntityFilter::input: callback first, then store the update if it is newer"""

    def __init__(self):
        self.stored = []
        self.callback = None

    def setScriptInputCallback(self, callback):
        self.callback = callback

    def input(self, time, space_id, parent_id, position, position_error, direction):
        if self.callback:
            self.callback(time, space_id, parent_id, position, position_error, direction)
        if not self.stored or time > self.stored[-1][0]:
            self.stored.append((time, position, direction))


class Vehicle(object):
    isStarted = True
    isPlayerVehicle = False

    def __init__(self, yaw_limits, engine_mode=(3, 4)):
        gun = type('Gun', (), {'turretYawLimits': yaw_limits})
        chassis = type('Chassis', (), {'topRightCarryingPoint': (1.2, 2.0)})
        self.id = 0
        self.typeDescriptor = type('Descr', (), {'gun': gun, 'chassis': chassis})
        self.filter = Filter()
        self.engineMode = engine_mode
        self.engine_calls = []
        self.effect_calls = []
        self.track_speeds = []
        self.appearance = self.customEffectManager = self

    def isAlive(self):
        return True

    def changeEngineMode(self, mode):
        self.engine_calls.append(mode)

    def disableDefaultSelectors(self, chassis, hull):
        self.effect_calls.append((chassis, hull))

    def updateTracksScroll(self, left, right):
        self.track_speeds.append((left, right))


class World(object):
    """Ground given by height(x, z) and an optional wall at a z coordinate"""
    height = staticmethod(lambda x, z: 0.0)
    wall_z = None

    @classmethod
    def collide_segment(cls, space_id, start, end, flags):
        y = cls.height(start[0], start[2])
        return type('Hit', (), {'closestPoint': Vector3((start[0], y, start[2]))}) if end[1] <= y <= start[1] else None

    @classmethod
    def collide_dynamic_static(cls, space_id, start, end, flags, vehicle_id, part, collider):
        return (end, False) if cls.wall_z is not None and start[2] <= cls.wall_z <= end[2] else None


def install_stubs(vehicles):
    bigworld = types.ModuleType('BigWorld')
    bigworld.entities = vehicles
    bigworld.wg_collideSegment = World.collide_segment
    bigworld.wg_collideDynamicStatic = World.collide_dynamic_static
    arena = type('Arena', (), {'vehicles': vehicles})
    bigworld.player = lambda: type('Avatar', (), {'arena': arena})
    math_module = types.ModuleType('Math')
    math_module.Matrix = Matrix
    math_module.Vector3 = Vector3
    constants = types.ModuleType('constants')
    constants.ARENA_PERIOD = type('ARENA_PERIOD', (), {'BATTLE': 3, 'AFTERBATTLE': 4})
    sys.modules.update({'BigWorld': bigworld, 'Math': math_module, 'constants': constants})


def drive(vehicle, rate, speeds, tilt=0.0, start=0.0):
    """Turn at a constant rate on a slope while moving forward, like the server does after the battle"""
    slope = Matrix()
    slope.setRotateYPR((0.0, tilt, 0.0))
    position = Vector3((0.0, World.height(0.0, 0.0), 0.0))
    for i, speed in enumerate(speeds):
        rotation = Matrix()
        rotation.setRotateY(rate * i / 10.0)
        rotation.postMultiply(slope)
        vehicle.filter.input(start + i / 10.0, 1, 0, position, (0, 0, 0),
                             (rotation.roll, rotation.pitch, rotation.yaw))
        position = position + rotation.applyVector((0.0, 0.0, speed / 10.0))
        position = Vector3((position[0], World.height(position[0], position[2]), position[2]))
    return slope.up


def steps(vehicle):
    """Movement between the stored updates: (sideways, forward, turn)"""
    result = []
    stored = vehicle.filter.stored
    for (_, pos_a, dir_a), (_, pos_b, dir_b) in zip(stored, stored[1:]):
        a, b = Matrix(), Matrix()
        a.setRotateYPR((dir_a[2], dir_a[1], dir_a[0]))
        b.setRotateYPR((dir_b[2], dir_b[1], dir_b[0]))
        a.invert()
        move = a.applyVector(Vector3(pos_b) - pos_a)
        a.preMultiply(b)
        result.append((move[0], move[2], a.yaw))
    return result


def test():
    from no_post_battle_spin import patch
    limits = (-0.1, 0.1)
    circling, driving, sliding, blocked, straight, tipping = [Vehicle(limits) for _ in range(6)]
    turreted = Vehicle(None)
    install_stubs(dict(enumerate([circling, driving, sliding, blocked, straight, tipping, turreted])))

    patch._on_arena_period_change(3)
    assert circling.filter.callback is None
    patch._on_arena_period_change(4)
    assert circling.filter.callback and not turreted.filter.callback

    # Pivoting around one track on a slope: fades out without speeding up or reversing, then stands still
    rate = math.radians(40)
    World.height = staticmethod(lambda x, z: -math.tan(math.radians(20)) * z)
    up = drive(circling, rate, [1.1] * 31, tilt=math.radians(20))
    moves = steps(circling)
    assert len(moves) == 30
    for (_, move, turn), (_, next_move, next_turn) in zip(moves, moves[1:]):
        assert 0.11 + 1e-6 >= move >= next_move - 1e-6
        assert rate / 10 + 1e-6 >= turn >= next_turn - 1e-6
    assert moves[0][2] > 0.01
    assert max(abs(value) for move in moves[5:] for value in move) < 1e-5
    for _, _, (roll, pitch, yaw) in circling.filter.stored:
        rotation = Matrix()
        rotation.setRotateYPR((yaw, pitch, roll))
        # Hull stays aligned with the slope
        assert max(abs(a - b) for a, b in zip(rotation.up, up)) < 1e-3
    assert circling.engine_calls == [(1, 0)] and circling.effect_calls == [(True, False)]

    # Braking in a curve: goes straight on along the ground, which is higher than on the server's path
    speeds = [max(11.0 - 0.6 * i, 0.0) for i in range(41)]
    World.height = staticmethod(lambda x, z: 0.1 * z)
    driving.isPlayerVehicle = True
    drive(driving, rate, speeds)
    moves = steps(driving)
    assert len(moves) == 40
    assert max(abs(turn) for _, _, turn in moves[5:]) < 1e-6
    assert max(abs(value) for move in moves[22:] for value in move) < 1e-6
    for _, position, direction in driving.filter.stored[25:]:
        assert abs(position[1] - 0.1 * position[2]) < 1e-6
    positions = [Vector3(update[1]) for update in driving.filter.stored]
    heading = driving.filter.stored[-1][2][2]
    for a, b in zip(positions[6:18], positions[7:19]):
        assert abs(math.atan2(b[0] - a[0], b[2] - a[2]) - heading) < 1e-6

    # The tracks run with the shown movement: the outer one faster at first, never backwards, then both stop
    assert circling.track_speeds == []
    tracks = driving.track_speeds
    assert len(tracks) == 40 and tracks[0][0] > tracks[0][1] > 0.0
    for (left, right), (_, move, _) in zip(tracks[5:], moves[5:]):
        assert abs(left - right) < 1e-6 and left >= 0.0
        assert abs(left - move * 10.0) < 1e-3
    assert max(tracks[22]) < 1e-6

    # Sliding down without braking: stops within the distance checked for obstacles
    drive(sliding, rate, [6.0] * 41)
    moves = steps(sliding)
    assert sum(move for _, move, _ in moves) < 6.0
    assert max(abs(value) for move in moves[25:] for value in move) < 1e-6

    # A wall ahead: follows the regular curve until it is slow
    World.height = staticmethod(lambda x, z: 0.0)
    World.wall_z = 10.0
    drive(blocked, rate, speeds)
    World.wall_z = None
    moves = steps(blocked)
    assert all(abs(turn - rate / 10) < 1e-6 for _, _, turn in moves[:13])
    assert max(abs(side) for side, _, _ in moves) < 1e-6
    assert max(abs(value) for move in moves[20:] for value in move) < 1e-6

    # Stopping without turning is left to the server
    drive(straight, 0.0, [max(11.0 - 0.6 * i, 0.0) for i in range(31)])
    assert [update[0] for update in straight.filter.stored] == [i / 10.0 for i in range(31)]
    assert straight.engine_calls == straight.effect_calls == []

    # So is tipping over
    drive(tipping, rate, [0.0] * 31, tilt=math.radians(50))
    assert [update[0] for update in tipping.filter.stored] == [i / 10.0 for i in range(31)]

    # Rewinding a replay plays the original updates
    circling.filter.stored = []
    drive(circling, rate, [0.0] * 31, start=-10.0)
    assert abs(circling.filter.stored[-1][2][2] - rate * 3) < 1e-6
    print('ok')


if __name__ == '__main__':
    test()

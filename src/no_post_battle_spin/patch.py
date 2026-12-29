"""
When the battle ends, the server brakes every vehicle but stops updating the hull
auto-rotation of vehicles with limited gun traverse. If the hull was turning towards
the aim point at that moment, it keeps turning at a constant rate forever, which also
moves the vehicle around a bit.
Inputs are no longer accepted by then, so the movement updates received by the client
are changed instead: the rotation is faded out and the vehicle brakes straight ahead at
the speed sent by the server. If there is no room for that, it follows the regular
curve until it is slow.
"""
import math

from no_post_battle_spin.util import safe

_BRAKE_SPEED = 3.0    # m/s, above pivoting around one track, which moves at up to 1.6 m/s
_BRAKE_TURN = 0.05    # rad/s, leave vehicles alone which aren't turning
_BRAKE_UPRIGHT = 0.8  # cosine of the hull tilt, don't stop vehicles in midair which are tipping over
_BRAKE_DECEL = 4.5    # m/s^2, lowest regular deceleration, vehicles sliding downhill are stopped earlier
_BRAKE_TIME = 0.5     # seconds to fade out the movement, similar to a regular stop
_SETTLE_TIME = 1.0    # seconds to let the hull rock back after the stop
_TIME_STEP = 0.001    # seconds, see _HullBrake.on_input
_PATH_STEP = 2.0      # meters between the ground checks along the path
_COLLISION_FLAGS = 128  # skip what projectiles pass through, like the game does
_ENGINE_IDLE = (1, 0)

_arena_period_listener_active = False


def _live_vehicle(vehicle_id):
    import BigWorld
    veh = BigWorld.entities.get(vehicle_id)
    return veh if (veh and veh.isStarted and veh.isAlive()) else None


def _ground_height(space_id, point):
    import BigWorld
    import Math
    hit = BigWorld.wg_collideSegment(space_id, point + Math.Vector3((0.0, 1.0, 0.0)),
                                     point - Math.Vector3((0.0, 2.0, 0.0)), _COLLISION_FLAGS)
    return hit.closestPoint[1] if hit else None


def _ground_pose(vehicle, space_id, position, rotation):
    """Height, roll and pitch of the ground below the tracks, None if there is no ground"""
    half_width, half_length = vehicle.typeDescriptor.chassis.topRightCarryingPoint
    heights = [_ground_height(space_id, position + rotation.applyVector((x, 0.0, z)))
               for x in (-half_width, half_width) for z in (-half_length, half_length)]
    if None in heights:
        return None

    left_rear, left_front, right_rear, right_front = heights
    return (sum(heights) / 4.0,
            math.atan2(right_rear + right_front - left_rear - left_front, 4.0 * half_width),
            math.atan2(left_rear + right_rear - left_front - right_front, 4.0 * half_length))


def _is_path_clear(vehicle, space_id, position, rotation, distance):
    """Check for obstacles and drops where the vehicle would brake straight ahead"""
    import BigWorld
    import Math
    half_width, half_length = vehicle.typeDescriptor.chassis.topRightCarryingPoint
    # Fading out the movement at the end takes some extra space
    length = abs(distance) + half_length + _PATH_STEP
    forward = rotation.applyVector((0.0, 0.0, math.copysign(_PATH_STEP, distance)))
    forward = Math.Vector3((forward[0], 0.0, forward[2]))
    above = Math.Vector3((0.0, 1.0, 0.0))

    for x in (-half_width, 0.0, half_width):
        point = position + rotation.applyVector((x, 0.0, 0.0))
        for _ in range(int(math.ceil(length / _PATH_STEP))):
            ahead = point + forward
            if BigWorld.wg_collideDynamicStatic(space_id, point + above, ahead + above,
                                                _COLLISION_FLAGS, vehicle.id, -1, 0):
                return False
            height = _ground_height(space_id, ahead)
            if height is None:
                return False
            point = Math.Vector3((ahead[0], height, ahead[2]))
    return True


def _angle_between(old, new):
    return math.atan2(math.sin(new - old), math.cos(new - old))


class _HullBrake(object):

    def __init__(self, vehicle_id):
        self._vehicle_id = vehicle_id
        self._time = None
        self._position = None
        self._rotation = None
        self._turn_brake_start = None
        self._move_brake_start = None
        self._distance_left = 0.0
        self._removed_yaw = 0.0
        self._ground_offset = None
        self._shown_position = None
        self._shown_direction = None
        self._is_stopped = False
        self._is_injecting = False

    # Called by the filter for each server update, right before the filter stores it.
    # The update itself can't be changed, but the filter drops updates which are older
    # than the latest one, so storing a slightly newer one replaces it.
    @safe
    def on_input(self, time, space_id, parent_id, position, position_error, direction):
        import Math

        # Skip our own update and outdated ones, e.g. after rewinding a replay
        if self._is_injecting or (self._time is not None and time <= self._time):
            return

        vehicle = _live_vehicle(self._vehicle_id)
        if not vehicle:
            return

        # The direction is stored as (roll, pitch, yaw)
        position = Math.Vector3(position)
        rotation = Math.Matrix()
        rotation.setRotateYPR((direction[2], direction[1], direction[0]))

        last_time, last_position, last_rotation = self._time, self._position, self._rotation
        self._time, self._position, self._rotation = time, position, rotation
        if last_time is None:
            return

        # Get the movement in the hull's own space since the last update
        to_hull = Math.Matrix(last_rotation)
        to_hull.invert()
        step = to_hull.applyVector(position - last_position)
        to_hull.preMultiply(rotation)
        turn = to_hull.yaw
        elapsed = time - last_time
        is_slow = step.length <= _BRAKE_SPEED * elapsed

        if self._turn_brake_start is None:
            if (abs(turn) < _BRAKE_TURN * elapsed or
                    rotation.applyVector((0.0, 1.0, 0.0))[1] < _BRAKE_UPRIGHT):
                return
            speed = step[2] / elapsed
            distance = speed * abs(speed) / (2.0 * _BRAKE_DECEL)
            if not is_slow and not _is_path_clear(vehicle, space_id, last_position, last_rotation, distance):
                return
            self._distance_left = abs(distance)
            self._turn_brake_start = last_time
            self._shown_position = last_position
            self._shown_direction = (last_rotation.roll, last_rotation.pitch, last_rotation.yaw)

        if self._move_brake_start is None:
            self._distance_left -= step.length
            if is_slow or self._distance_left <= 0.0:
                self._move_brake_start = last_time

        turn_brake = min((time - self._turn_brake_start) / _BRAKE_TIME, 1.0)
        move_brake = settle = 0.0
        if self._move_brake_start is not None:
            brake_time = time - self._move_brake_start
            move_brake = min(brake_time / _BRAKE_TIME, 1.0)
            settle = min(max(brake_time - _BRAKE_TIME, 0.0) / _SETTLE_TIME, 1.0)

        if settle < 1.0:
            # Move along the shown heading, otherwise the vehicle would slide sideways
            shown = Math.Matrix()
            shown.setRotateY(-self._removed_yaw)
            shown.postMultiply(last_rotation)
            shown_position = self._shown_position + shown.applyVector(step) * (1.0 - move_brake)

            # Undo the rotation around the hull's own up axis to keep it aligned with the ground
            self._removed_yaw += turn * turn_brake
            shown.setRotateY(-self._removed_yaw)
            shown.postMultiply(rotation)
            self._place(vehicle, space_id, position, shown_position, shown, 1.0 - settle)

        self._is_injecting = True
        try:
            vehicle.filter.input(time + _TIME_STEP, space_id, parent_id, self._shown_position,
                                 position_error, self._shown_direction)
        finally:
            self._is_injecting = False

        # The server sends the track speeds of the own vehicle separately, right before the movement
        # update. They still belong to the rotation, so replace them with the shown movement.
        if vehicle.isPlayerVehicle:
            speed = step[2] * (1.0 - move_brake) / elapsed
            turn_speed = turn * (1.0 - turn_brake) / elapsed * vehicle.typeDescriptor.chassis.topRightCarryingPoint[0]
            vehicle.appearance.updateTracksScroll(speed + turn_speed, speed - turn_speed)

        if move_brake >= 1.0 and not self._is_stopped:
            self._is_stopped = True
            self._stop_effects(vehicle)

    def _place(self, vehicle, space_id, server_position, position, rotation, weight):
        """Put the hull on the ground at the shown position the way it sits on the ground on the server"""
        import Math
        old_height = self._shown_position[1]
        old_roll, old_pitch, old_yaw = self._shown_direction

        server_ground = _ground_pose(vehicle, space_id, server_position, rotation)
        shown_ground = _ground_pose(vehicle, space_id, position, rotation)
        if server_ground and shown_ground:
            offset = [pose - ground for pose, ground in
                      zip((server_position[1], rotation.roll, rotation.pitch), server_ground)]
            # Smoothed, because the ground is rougher than the way the suspension follows it
            self._ground_offset = [(old + new) / 2.0 for old, new in zip(self._ground_offset or offset, offset)]
            height, roll, pitch = [ground + offset for ground, offset in zip(shown_ground, self._ground_offset)]
        else:
            height, roll, pitch = old_height, old_roll, old_pitch

        self._shown_position = Math.Vector3(
            (position[0], old_height + (height - old_height) * weight, position[2]))
        self._shown_direction = (old_roll + _angle_between(old_roll, roll) * weight,
                                 old_pitch + _angle_between(old_pitch, pitch) * weight,
                                 old_yaw + _angle_between(old_yaw, rotation.yaw) * weight)

    @staticmethod
    def _stop_effects(vehicle):
        # The server doesn't update the engine anymore either, so stop it from revving
        if vehicle.engineMode[0] > _ENGINE_IDLE[0]:
            vehicle.appearance.changeEngineMode(_ENGINE_IDLE)

        # Disable dirt particles thrown by tracks, but keep the exhaust
        effects = vehicle.appearance.customEffectManager
        if effects:
            effects.disableDefaultSelectors(True, False)


@safe
def _brake_hull(vehicle_id):
    # Skip destroyed or non-existent vehicles
    vehicle = _live_vehicle(vehicle_id)
    if not vehicle:
        return

    # Skip vehicles with a full 360-degree turret, they stop on their own
    if vehicle.typeDescriptor.gun.turretYawLimits is None:
        return

    vehicle.filter.setScriptInputCallback(_HullBrake(vehicle_id).on_input)


@safe
def _on_arena_period_change(period, *args):
    from constants import ARENA_PERIOD
    if period != ARENA_PERIOD.AFTERBATTLE:
        return

    import BigWorld
    for vehicle_id in BigWorld.player().arena.vehicles:
        _brake_hull(vehicle_id)


def apply_patch():
    global _arena_period_listener_active
    if _arena_period_listener_active:
        return

    from PlayerEvents import g_playerEvents
    g_playerEvents.onArenaPeriodChange += _on_arena_period_change
    _arena_period_listener_active = True


def remove_patch():
    global _arena_period_listener_active
    if not _arena_period_listener_active:
        return

    from PlayerEvents import g_playerEvents
    g_playerEvents.onArenaPeriodChange -= _on_arena_period_change
    _arena_period_listener_active = False

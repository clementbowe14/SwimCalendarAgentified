import pytest
import datetime
from app.routing import BaseRoutingProvider, HaversineRoutingProvider, RouteEstimate
from app.engine import BufferPolicy, DistanceBufferTier, SwimSchedulerConstraintEngine
from app.models import LocationInfo

@pytest.fixture
def routing():
    return HaversineRoutingProvider()

@pytest.fixture
def policy():
    return BufferPolicy(
        distance_buffers_enabled=True,
        post_break_recovery_mins=15,
        distance_buffer_tiers=(
            DistanceBufferTier(0, 4.999, 10),
            DistanceBufferTier(5, 10, 20),
            DistanceBufferTier(10.001, None, 30),
        ),
    )


@pytest.fixture
def engine(routing, policy):
    return SwimSchedulerConstraintEngine(routing, policy)

def test_distance_buffer_tiers(engine):
    # Tier 1: x < 5 miles -> 10 mins
    assert engine.get_inter_lesson_buffer_minutes(2.5) == 10
    assert engine.get_inter_lesson_buffer_minutes(4.99) == 10

    # Tier 2: 5 <= x <= 10 miles -> 20 mins
    assert engine.get_inter_lesson_buffer_minutes(5.0) == 20
    assert engine.get_inter_lesson_buffer_minutes(7.5) == 20
    assert engine.get_inter_lesson_buffer_minutes(10.0) == 20

    # Tier 3: x > 10 miles -> 30 mins
    assert engine.get_inter_lesson_buffer_minutes(10.1) == 30
    assert engine.get_inter_lesson_buffer_minutes(15.0) == 30

def test_15min_ceiling_rounding(engine):
    # Exactly on boundary -> unchanged
    t1 = datetime.datetime(2026, 8, 20, 10, 0, 0)
    assert engine.apply_15min_ceiling(t1) == t1

    # 10:01 AM -> 10:15 AM
    t2 = datetime.datetime(2026, 8, 20, 10, 1, 0)
    assert engine.apply_15min_ceiling(t2) == datetime.datetime(2026, 8, 20, 10, 15, 0)

    # 10:07 AM -> 10:15 AM
    t3 = datetime.datetime(2026, 8, 20, 10, 7, 30)
    assert engine.apply_15min_ceiling(t3) == datetime.datetime(2026, 8, 20, 10, 15, 0)

    # 10:46 AM -> 11:00 AM
    t4 = datetime.datetime(2026, 8, 20, 10, 46, 0)
    assert engine.apply_15min_ceiling(t4) == datetime.datetime(2026, 8, 20, 11, 0, 0)

def test_post_break_buffer(engine):
    break_end = datetime.datetime(2026, 8, 20, 13, 0, 0) # 1:00 PM
    travel_mins = 18
    distance_miles = 6.5

    # After break rule: break_end + travel_mins + 15 min break buffer
    # 1:00 PM + 18m travel + 15m buffer = 1:33 PM
    # 1:33 PM ceiling rounded to 15m -> 1:45 PM
    earliest = engine.compute_earliest_start_time(
        prev_end_time=break_end,
        travel_time_mins=travel_mins,
        distance_miles=distance_miles,
        is_after_break=True
    )
    assert earliest == datetime.datetime(2026, 8, 20, 13, 45, 0)

def test_first_lesson_start_location(engine, routing):
    main_loc = LocationInfo(address="Base", lat=30.2672, lng=-97.7431, is_instructor_facility=True)
    target_loc = LocationInfo(address="North Pool", lat=30.3300, lng=-97.7200, is_instructor_facility=False)

    day_start = datetime.datetime(2026, 8, 20, 8, 0, 0)
    day_end = datetime.datetime(2026, 8, 20, 17, 0, 0)

    slots = engine.find_available_slots_for_day(
        day_start=day_start,
        day_end=day_end,
        instructor_main_location=main_loc,
        existing_events=[],
        target_location=target_loc,
        duration_mins=60
    )

    # Must return slots starting on or after day_start + travel_mins (ceiling rounded)
    assert len(slots) > 0
    first_slot = slots[0]
    dist, travel = routing.get_distance_and_travel_time((main_loc.lat, main_loc.lng), (target_loc.lat, target_loc.lng))
    expected_earliest = engine.apply_15min_ceiling(day_start + datetime.timedelta(minutes=travel))
    assert first_slot.start_time == expected_earliest
    evidence = first_slot.evidence
    assert evidence is not None
    assert (evidence.from_shift_start, evidence.free_at, evidence.gap_end_at) == (True, day_start, day_end)
    assert evidence.ready_at == day_start + datetime.timedelta(minutes=travel)
    assert evidence.search_start_at is None
    assert evidence.rounded_start_at == (first_slot.start_time if evidence.ready_at < expected_earliest else None)
    assert slots[1].evidence.rounded_start_at is None
    assert evidence.outbound is None


class RecordingRoutingProvider(BaseRoutingProvider):
    provider_name = "recording"

    def __init__(self):
        self.calls = []

    def estimate_route(self, origin_coords, dest_coords, departure_time=None, traffic_mode="none"):
        self.calls.append(
            {
                "origin": origin_coords,
                "destination": dest_coords,
                "departure_time": departure_time,
                "traffic_mode": traffic_mode,
            }
        )
        return RouteEstimate(
            distance_miles=1.0,
            travel_time_mins=5,
            duration_seconds=300,
            provider=self.provider_name,
        )

    def geocode(self, address: str):
        return (30.2672, -97.7431)


def test_engine_passes_departure_context_to_routing_provider(policy):
    routing = RecordingRoutingProvider()
    engine = SwimSchedulerConstraintEngine(routing, policy)
    main_loc = LocationInfo(address="Base", lat=30.0, lng=-97.0, is_instructor_facility=True)
    target_loc = LocationInfo(address="Target", lat=30.1, lng=-97.1, is_instructor_facility=False)
    next_loc = LocationInfo(address="Next", lat=30.2, lng=-97.2, is_instructor_facility=False)

    slots = engine.find_available_slots_for_day(
        day_start=datetime.datetime(2026, 8, 20, 8, 0),
        day_end=datetime.datetime(2026, 8, 20, 11, 0),
        instructor_main_location=main_loc,
        existing_events=[
            {
                "id": "app_next",
                "start_time": datetime.datetime(2026, 8, 20, 10, 0),
                "end_time": datetime.datetime(2026, 8, 20, 10, 45),
                "lat": next_loc.lat,
                "lng": next_loc.lng,
                "is_break": False,
            }
        ],
        target_location=target_loc,
        duration_mins=30,
    )

    assert slots
    assert all(call["departure_time"] is not None for call in routing.calls)
    assert datetime.datetime(2026, 8, 20, 8, 0) in {
        call["departure_time"] for call in routing.calls
    }
    assert slots[0].end_time in {call["departure_time"] for call in routing.calls}


class ReturnLegTrafficProvider(RecordingRoutingProvider):
    def estimate_route(self, origin_coords, dest_coords, departure_time=None, traffic_mode="none"):
        self.calls.append(
            {
                "origin": origin_coords,
                "destination": dest_coords,
                "departure_time": departure_time,
                "traffic_mode": traffic_mode,
            }
        )
        travel_time = 25 if departure_time == datetime.datetime(2026, 8, 20, 9, 30) else 5
        return RouteEstimate(
            distance_miles=1.0,
            travel_time_mins=travel_time,
            duration_seconds=travel_time * 60,
            provider=self.provider_name,
        )


def test_engine_uses_candidate_end_time_for_return_leg_routing(policy):
    routing = ReturnLegTrafficProvider()
    engine = SwimSchedulerConstraintEngine(routing, policy)
    main_loc = LocationInfo(address="Base", lat=30.0, lng=-97.0, is_instructor_facility=True)
    target_loc = LocationInfo(address="Target", lat=30.1, lng=-97.1, is_instructor_facility=False)

    search = {
        "day_start": datetime.datetime(2026, 8, 20, 8, 0),
        "day_end": datetime.datetime(2026, 8, 20, 11, 0),
        "instructor_main_location": main_loc,
        "existing_events": [
            {
                "id": "app_next",
                "start_time": datetime.datetime(2026, 8, 20, 10, 0),
                "end_time": datetime.datetime(2026, 8, 20, 10, 45),
                "lat": 30.2,
                "lng": -97.2,
                "is_break": False,
            }
        ],
        "target_location": target_loc,
        "duration_mins": 30,
    }
    slots = engine.find_available_slots_for_day(**search)

    no_distance_buffer_engine = SwimSchedulerConstraintEngine(
        ReturnLegTrafficProvider(),
        BufferPolicy(
            distance_buffers_enabled=False,
            post_break_recovery_mins=policy.post_break_recovery_mins,
            distance_buffer_tiers=policy.distance_buffer_tiers,
        ),
    )
    slots_without_outbound_buffer = no_distance_buffer_engine.find_available_slots_for_day(
        **search
    )

    return_leg_departure = datetime.datetime(2026, 8, 20, 9, 30)
    candidate_start = datetime.datetime(2026, 8, 20, 9, 0)
    assert return_leg_departure in {
        call["departure_time"] for call in routing.calls
    }
    assert candidate_start in {
        slot.start_time for slot in slots_without_outbound_buffer
    }
    assert candidate_start not in {slot.start_time for slot in slots}


def test_engine_requires_an_explicit_policy(routing):
    with pytest.raises(TypeError):
        SwimSchedulerConstraintEngine(routing)


def test_locationless_blocker_is_always_a_temporal_boundary(policy):
    routing = RecordingRoutingProvider()
    engine = SwimSchedulerConstraintEngine(routing, policy)
    slots = engine.find_available_slots_for_day(
        day_start=datetime.datetime(2026, 8, 20, 8, 0),
        day_end=datetime.datetime(2026, 8, 20, 12, 0),
        instructor_main_location=LocationInfo(
            address="Base",
            lat=30.0,
            lng=-97.0,
            is_instructor_facility=True,
        ),
        existing_events=[
            {
                "id": "block_personal",
                "event_type": "block",
                "blocker_kind": "personal",
                "start_time": datetime.datetime(2026, 8, 20, 9, 0),
                "end_time": datetime.datetime(2026, 8, 20, 10, 0),
                "lat": None,
                "lng": None,
                "is_break": False,
            }
        ],
        target_location=LocationInfo(
            address="Target",
            lat=30.1,
            lng=-97.1,
            is_instructor_facility=False,
        ),
        duration_mins=30,
    )

    assert slots
    assert all(
        slot.end_time <= datetime.datetime(2026, 8, 20, 9, 0)
        or slot.start_time >= datetime.datetime(2026, 8, 20, 10, 0)
        for slot in slots
    )


def test_only_break_kind_applies_post_break_recovery(policy):
    main_location = LocationInfo(
        address="Base",
        lat=30.0,
        lng=-97.0,
        is_instructor_facility=True,
    )
    target_location = LocationInfo(
        address="Target",
        lat=30.1,
        lng=-97.1,
        is_instructor_facility=False,
    )

    def first_after(kind):
        engine = SwimSchedulerConstraintEngine(RecordingRoutingProvider(), policy)
        slots = engine.find_available_slots_for_day(
            day_start=datetime.datetime(2026, 8, 20, 8, 0),
            day_end=datetime.datetime(2026, 8, 20, 12, 0),
            instructor_main_location=main_location,
            existing_events=[
                {
                    "id": f"block_{kind}",
                    "event_type": "block",
                    "blocker_kind": kind,
                    "start_time": datetime.datetime(2026, 8, 20, 9, 0),
                    "end_time": datetime.datetime(2026, 8, 20, 10, 0),
                    "lat": None,
                    "lng": None,
                    "is_break": kind == "break",
                }
            ],
            target_location=target_location,
            duration_mins=30,
        )
        return next(slot for slot in slots if slot.start_time >= datetime.datetime(2026, 8, 20, 10, 0))

    assert first_after("personal").start_time == datetime.datetime(2026, 8, 20, 10, 15)
    assert first_after("unavailable").start_time == datetime.datetime(2026, 8, 20, 10, 15)
    assert first_after("break").start_time == datetime.datetime(2026, 8, 20, 10, 30)


def test_located_personal_event_becomes_the_next_travel_anchor(policy):
    routing = RecordingRoutingProvider()
    engine = SwimSchedulerConstraintEngine(routing, policy)
    event_coords = (30.4, -97.4)
    engine.find_available_slots_for_day(
        day_start=datetime.datetime(2026, 8, 20, 8, 0),
        day_end=datetime.datetime(2026, 8, 20, 12, 0),
        instructor_main_location=LocationInfo(
            address="Base",
            lat=30.0,
            lng=-97.0,
            is_instructor_facility=True,
        ),
        existing_events=[
            {
                "id": "block_doctor",
                "event_type": "block",
                "blocker_kind": "personal",
                "start_time": datetime.datetime(2026, 8, 20, 9, 0),
                "end_time": datetime.datetime(2026, 8, 20, 10, 0),
                "lat": event_coords[0],
                "lng": event_coords[1],
                "is_break": False,
            }
        ],
        target_location=LocationInfo(
            address="Target",
            lat=30.1,
            lng=-97.1,
            is_instructor_facility=False,
        ),
        duration_mins=30,
    )

    assert any(
        call["origin"] == event_coords
        and call["departure_time"] == datetime.datetime(2026, 8, 20, 10, 0)
        for call in routing.calls
    )


class LocationlessLookaheadRoutingProvider(RecordingRoutingProvider):
    def estimate_route(self, origin_coords, dest_coords, departure_time=None, traffic_mode="none"):
        self.calls.append(
            {
                "origin": origin_coords,
                "destination": dest_coords,
                "departure_time": departure_time,
                "traffic_mode": traffic_mode,
            }
        )
        travel_time = 60 if origin_coords == (30.1, -97.1) and dest_coords == (30.4, -97.4) else 5
        return RouteEstimate(
            distance_miles=1.0,
            travel_time_mins=travel_time,
            duration_seconds=travel_time * 60,
            provider=self.provider_name,
        )


def test_candidate_before_locationless_blockers_must_reach_next_physical_event(policy):
    routing = LocationlessLookaheadRoutingProvider()
    engine = SwimSchedulerConstraintEngine(routing, policy)
    slots = engine.find_available_slots_for_day(
        day_start=datetime.datetime(2026, 8, 20, 8, 0),
        day_end=datetime.datetime(2026, 8, 20, 12, 0),
        instructor_main_location=LocationInfo(
            address="Base",
            lat=30.0,
            lng=-97.0,
            is_instructor_facility=True,
        ),
        existing_events=[
            {
                "id": "block_one",
                "event_type": "block",
                "blocker_kind": "unavailable",
                "start_time": datetime.datetime(2026, 8, 20, 9, 0),
                "end_time": datetime.datetime(2026, 8, 20, 9, 30),
                "lat": None,
                "lng": None,
                "is_break": False,
            },
            {
                "id": "block_two",
                "event_type": "block",
                "blocker_kind": "personal",
                "start_time": datetime.datetime(2026, 8, 20, 9, 45),
                "end_time": datetime.datetime(2026, 8, 20, 10, 15),
                "lat": None,
                "lng": None,
                "is_break": False,
            },
            {
                "id": "physical_next",
                "event_type": "lesson",
                "start_time": datetime.datetime(2026, 8, 20, 11, 0),
                "end_time": datetime.datetime(2026, 8, 20, 11, 30),
                "lat": 30.4,
                "lng": -97.4,
                "is_break": False,
            },
        ],
        target_location=LocationInfo(
            address="Target",
            lat=30.1,
            lng=-97.1,
            is_instructor_facility=False,
        ),
        duration_mins=30,
    )

    assert not [slot for slot in slots if slot.end_time <= datetime.datetime(2026, 8, 20, 9, 0)]
    assert any(
        call["origin"] == (30.1, -97.1)
        and call["destination"] == (30.4, -97.4)
        and call["departure_time"] == datetime.datetime(2026, 8, 20, 10, 15)
        for call in routing.calls
    )

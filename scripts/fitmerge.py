"""Merge a Peloton workout FIT (from P2G) into the FIT recorded by a Garmin device.

The device file is the base, so everything the watch/band recorded is kept:
heart rate, cadence, running dynamics, temperature, run/walk detection,
Connect IQ fields (e.g. Running Power IQ), Training Effect, calories.

From Peloton we take:
  * the start time and duration (device samples outside Peloton's class are trimmed)
  * speed and distance (the Tread/Bike/Row belt or flywheel, more accurate than
    wrist estimates indoors), when Peloton has them
  * power (Peloton's Output, in watts), incline as grade, and elevation
    (altitude and total ascent, from the Tread's incline)
  * cadence / heart rate only where the device recorded none
  * the activity type: whatever the device was set to (e.g. Cardio or Yoga), the
    merged activity becomes Peloton's type (Treadmill Running, Indoor Cycling,
    Indoor Rowing, Strength, Stretching, ...)
  * calories, for Bike and Row classes only (Peloton's are based on measured
    power there); every other class keeps the device's heart-rate-based calories
"""
from fitkit import (FitFile, FILE_ID, SESSION, LAP, RECORD, EVENT, ACTIVITY,
                    TIMESTAMP, UINT8, SINT16, UINT16, UINT32)

# Record fields
R_HR, R_CAD, R_DIST, R_SPEED, R_POWER, R_GRADE, R_ESPEED = 3, 4, 5, 6, 7, 9, 73
R_ALT, R_EALT = 2, 78            # altitude: raw = (metres + 500) * 5 in both fields
S_ASCENT, S_DESCENT = 22, 23     # session total ascent/descent (metres)
L_ASCENT, L_DESCENT = 21, 22     # lap total ascent/descent (metres)
CALORIES, SPORT = 11, 5          # same field numbers in session and lap
RUNNING, CYCLING, WALKING, ROWING = 1, 2, 11, 15   # FIT sport values
INDOOR_ROWING = 14                                  # FIT sub_sport
SUB_SPORT = 6                                       # session sub_sport
LAP_SPORT, LAP_SUB_SPORT = 25, 39
SPORT_MSG = 12                                      # 'sport' message: sport 0, sub_sport 1, name 3
# Session / lap field numbers (they differ between the two messages)
S = dict(start=2, elapsed=7, timer=8, dist=9, avg_speed=14, max_speed=15,
         avg_power=20, max_power=21, e_avg_speed=124, e_max_speed=125)
L = dict(start=2, elapsed=7, timer=8, dist=9, avg_speed=13, max_speed=14,
         avg_power=19, max_power=20, e_avg_speed=110, e_max_speed=111)


def peloton_series(pfit):
    """timestamp -> dict of Peloton values."""
    series = {}
    for r in pfit.of(RECORD):
        ts = r.timestamp
        if ts is None:
            continue
        series[ts] = {
            "speed": r.get(R_ESPEED) if r.has(R_ESPEED) else r.get(R_SPEED),
            "power": r.get(R_POWER),
            "grade": r.get(R_GRADE),
            "cad": r.get(R_CAD),
            "hr": r.get(R_HR),
            "alt": r.get(R_EALT) if r.has(R_EALT) else r.get(R_ALT),
        }
    return series


def window(pfit):
    s = pfit.first(SESSION)
    start = s.get(S["start"])
    end = s.timestamp
    if start is None or end is None:
        ts = [r.timestamp for r in pfit.of(RECORD) if r.timestamp]
        start, end = min(ts), max(ts)
    return start, end


def _nearest(series, keys, ts, tolerance=2):
    # keys sorted; binary search for nearest Peloton sample within tolerance seconds
    import bisect
    i = bisect.bisect_left(keys, ts)
    best = None
    for j in (i - 1, i):
        if 0 <= j < len(keys):
            if best is None or abs(keys[j] - ts) < abs(best - ts):
                best = keys[j]
    if best is not None and abs(best - ts) <= tolerance:
        return series[best]
    return None


def merge(dfit, pfit):
    pstart, pend = window(pfit)
    series = peloton_series(pfit)
    keys = sorted(series)
    p_has_speed = any(v["speed"] for v in series.values())
    p_has_power = any(v["power"] for v in series.values())
    p_has_grade = any(v["grade"] is not None for v in series.values())
    p_has_alt = any(v["alt"] is not None for v in series.values())
    p_session = pfit.first(SESSION)
    p_total_dist = p_session.get(S["dist"]) if p_session else None  # centimetres

    out = []
    dist_cm = 0.0
    prev_ts = None
    record_vals = []  # (ts, speed_mm_s, dist_cm, power)
    for m in dfit.messages:
        if m.global_num == RECORD and m.timestamp is not None:
            ts = m.timestamp
            if ts < pstart or ts > pend:
                continue  # outside the Peloton class
            p = _nearest(series, keys, ts)
            if p:
                if p_has_speed and p["speed"] is not None:
                    if prev_ts is not None:
                        dist_cm += p["speed"] / 1000.0 * (ts - prev_ts) * 100
                    m.set(R_SPEED, p["speed"], UINT16) if p["speed"] <= 65534 else None
                    if m._find(R_ESPEED) is not None:
                        m.set(R_ESPEED, p["speed"], UINT32)
                    m.set(R_DIST, dist_cm, UINT32)
                if p_has_power and p["power"] is not None:
                    m.set(R_POWER, p["power"], UINT16)
                if p_has_grade and p["grade"] is not None:
                    m.set(R_GRADE, p["grade"], SINT16)
                if p_has_alt and p["alt"] is not None:
                    m.set(R_ALT, p["alt"], UINT16)
                    if m._find(R_EALT) is not None:
                        m.set(R_EALT, p["alt"])
                if p["cad"] is not None and not m.has(R_CAD):
                    m.set(R_CAD, p["cad"], UINT8)
                if p["hr"] is not None and not m.has(R_HR):
                    m.set(R_HR, p["hr"], UINT8)
            elif p_has_speed and m._find(R_DIST) is not None:
                m.set(R_DIST, dist_cm, UINT32)
            prev_ts = ts
            record_vals.append((ts, m.get(R_SPEED), m.get(R_DIST), m.get(R_POWER)))
        out.append(m)
    if not record_vals:
        raise ValueError("device recording does not overlap the Peloton class")

    # Scale record distances so they finish exactly on Peloton's total distance.
    if p_has_speed and p_total_dist and dist_cm > 0:
        k = p_total_dist / dist_cm
        for m in out:
            if m.global_num == RECORD and m.get(R_DIST) is not None and pstart <= (m.timestamp or 0) <= pend:
                m.set(R_DIST, m.get(R_DIST) * k)
        record_vals = [(ts, sp, (d * k if d is not None else None), pw) for ts, sp, d, pw in record_vals]
        dist_cm = p_total_dist

    def summarize(t0, t1):
        rows = [r for r in record_vals if t0 <= r[0] <= t1]
        speeds = [r[1] for r in rows if r[1] is not None]
        powers = [r[3] for r in rows if r[3] is not None]
        dists = [r[2] for r in rows if r[2] is not None]
        d = (max(dists) - min(dists)) if len(dists) > 1 else None
        if t0 <= pstart and dists:
            d = max(dists)
        return dict(
            dist=d,
            max_speed=max(speeds) if speeds else None,
            avg_power=sum(powers) / len(powers) if powers else None,
            max_power=max(powers) if powers else None,
        )

    final = []
    for m in out:
        g = m.global_num
        if g == LAP:
            start = m.get(L["start"])
            end = m.timestamp
            if start is not None and end is not None and (end <= pstart or start >= pend):
                continue
            start = max(start if start is not None else pstart, pstart)
            end = min(end if end is not None else pend, pend)
            m.set(L["start"], start)
            m.set(TIMESTAMP, end)
            for f in ("elapsed", "timer"):
                if m._find(L[f]) is not None:
                    m.set(L[f], (end - start) * 1000)
            _apply_totals(m, L, summarize(start, end), end - start, p_has_speed, p_has_power)
            if p_has_alt:
                up, down = _climb(series, start, end)
                m.set(L_ASCENT, up, UINT16)
                m.set(L_DESCENT, down, UINT16)
        elif g == SESSION:
            m.set(S["start"], pstart)
            m.set(TIMESTAMP, pend)
            m.set(S["elapsed"], (pend - pstart) * 1000, UINT32)
            m.set(S["timer"], (pend - pstart) * 1000, UINT32)
            t = summarize(pstart, pend)
            if p_has_speed:
                t["dist"] = dist_cm
            if p_session is not None:
                if p_session.get(S["avg_power"]) is not None:
                    t["avg_power"] = p_session.get(S["avg_power"])
                if p_session.get(S["max_power"]) is not None:
                    t["max_power"] = p_session.get(S["max_power"])
            _apply_totals(m, S, t, pend - pstart, p_has_speed, p_has_power)
            if p_has_alt or (p_session is not None and p_session.get(S_ASCENT) is not None):
                up, down = _climb(series, pstart, pend)
                if p_session is not None and p_session.get(S_ASCENT) is not None:
                    up = p_session.get(S_ASCENT)  # Peloton's own "Elevation" total
                m.set(S_ASCENT, up, UINT16)
                m.set(S_DESCENT, down, UINT16)
        elif g == ACTIVITY:
            if m._find(0) is not None:
                m.set(0, (pend - pstart) * 1000)  # total_timer_time
            m.set(TIMESTAMP, pend)
        elif g == FILE_ID:
            # A new file identity so Garmin doesn't reject the upload as a duplicate
            tc = m.get(4)
            if tc is not None:
                m.set(4, tc + 1)
        final.append(m)
    dfit.messages = final
    _use_peloton_calories(dfit, p_session)
    _use_peloton_activity_type(dfit, p_session)
    return dfit


def _use_peloton_activity_type(dfit, p_session):
    """The merged activity always takes Peloton's activity type."""
    if p_session is None:
        return
    sport = p_session.get(SPORT)
    if sport is None:
        return
    sub = p_session.get(SUB_SPORT, 0)
    if sport == ROWING and sub == 0:
        sub = INDOOR_ROWING  # the Peloton Row is always indoors
    for m in dfit.of(SESSION):
        m.set(SPORT, sport, 0x00)
        m.set(SUB_SPORT, sub, 0x00)
    for m in dfit.of(LAP):
        m.set(LAP_SPORT, sport, 0x00)
        m.set(LAP_SUB_SPORT, sub, 0x00)
    for m in dfit.of(SPORT_MSG):
        m.set(0, sport, 0x00)
        m.set(1, sub, 0x00)
        m.fields = [f for f in m.fields if f[0] != 3]  # drop the device's name ("Cardio")


def _use_peloton_calories(dfit, p_session):
    if p_session is None or p_session.get(SPORT) not in (CYCLING, ROWING):
        return
    p_cal = p_session.get(CALORIES)
    if not p_cal:
        return
    sessions = dfit.of(SESSION)
    d_cal = sum(m.get(CALORIES) or 0 for m in sessions)
    for m in sessions:
        m.set(CALORIES, p_cal, UINT16)
    laps = dfit.of(LAP)
    if d_cal > 0:  # keep each lap's share of the total
        for m in laps:
            if m.get(CALORIES) is not None:
                m.set(CALORIES, m.get(CALORIES) * p_cal / d_cal)
    elif len(laps) == 1:
        laps[0].set(CALORIES, p_cal, UINT16)


def _climb(series, t0, t1):
    """Total ascent/descent in metres from Peloton's altitude samples between t0 and t1."""
    alts = [series[t]["alt"] / 5.0 - 500 for t in sorted(series)
            if t0 <= t <= t1 and series[t]["alt"] is not None]
    up = sum(max(b - a, 0) for a, b in zip(alts, alts[1:]))
    down = sum(max(a - b, 0) for a, b in zip(alts, alts[1:]))
    return up, down


def _apply_totals(m, F, t, seconds, has_speed, has_power):
    if has_speed and t.get("dist") is not None:
        m.set(F["dist"], t["dist"], UINT32)
        avg = (t["dist"] / 100.0) / seconds * 1000 if seconds > 0 else None  # mm/s
        if avg is not None:
            m.set(F["avg_speed"], min(avg, 65534), UINT16)
            if m._find(F["e_avg_speed"]) is not None:
                m.set(F["e_avg_speed"], avg)
        if t.get("max_speed") is not None:
            m.set(F["max_speed"], min(t["max_speed"], 65534), UINT16)
            if m._find(F["e_max_speed"]) is not None:
                m.set(F["e_max_speed"], t["max_speed"])
    if has_power:
        if t.get("avg_power") is not None:
            m.set(F["avg_power"], t["avg_power"], UINT16)
        if t.get("max_power") is not None:
            m.set(F["max_power"], t["max_power"], UINT16)


def describe(fit):
    """Short summary for logs: which record fields exist, totals."""
    rec_fields = set()
    dev = set()
    for r in fit.of(RECORD):
        rec_fields.update(f[0] for f in r.fields if r.has(f[0]))
        dev.update((d[2], d[0]) for d in r.dev_fields)
    s = fit.first(SESSION)
    names = {3: "heart_rate", 4: "cadence", 5: "distance", 6: "speed", 7: "power", 9: "grade",
             13: "temperature", 39: "vertical_oscillation", 40: "stance_time_percent",
             41: "stance_time", 53: "fractional_cadence", 73: "enhanced_speed",
             83: "vertical_ratio", 84: "stance_time_balance", 85: "step_length",
             2: "altitude", 78: "enhanced_altitude", 253: "timestamp"}
    fields = sorted(names.get(n, f"field{n}") for n in rec_fields)
    summary = {}
    if s:
        summary = dict(start=s.get(S["start"]), seconds=(s.get(S["timer"]) or 0) / 1000,
                       distance_m=(s.get(S["dist"]) or 0) / 100, avg_power=s.get(S["avg_power"]),
                       calories=s.get(CALORIES), ascent_m=s.get(S_ASCENT),
                       training_effect=(s.get(24) or 0) / 10)
    return {"records": len(fit.of(RECORD)), "record_fields": fields,
            "developer_fields": len(dev), "session": summary}

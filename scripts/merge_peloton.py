#!/usr/bin/env python3
"""Merge each Peloton class with the Garmin device recording of the same workout.

Runs after P2G has uploaded the Peloton workouts. For every Peloton FIT that P2G
produced, it looks in Garmin Connect for an activity recorded by a Garmin device
(watch or band) that overlaps the class. If it finds one it:

  1. downloads the device's original FIT,
  2. merges the Peloton data into it (see fitmerge.py),
  3. uploads the merged file and gives it the Peloton class title,
  4. deletes the device-only activity and P2G's Peloton-only copy.

Progress is kept in <data>/merge_state.json so each class is merged once, and
any Peloton-only copy that P2G re-uploads later is removed. The device's
original FIT is kept in <data>/merge_backups/ (encrypted with the rest of the
data folder by the workflow) in case anything needs restoring.

Usage: merge_peloton.py --data DIR --peloton-fit-dir DIR [--dry-run]
"""
import argparse
import base64
import glob
import io
import json
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
import zipfile
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from fitkit import FitFile, FIT_EPOCH  # noqa: E402
import fitmerge  # noqa: E402

API = "https://connectapi.garmin.com"
UA = "GCM-iOS-5.7.2.1"
# P2G encrypts its stored Garmin tokens with this fixed key (Common/Helpers/Encryption.cs).
P2G_KEY = bytes([93, 200, 159, 57, 99, 83, 228, 185, 232, 146, 99, 32, 196, 228, 250, 171,
                 51, 127, 166, 88, 155, 7, 123, 92, 166, 216, 37, 103, 41, 240, 204, 70]).hex()
P2G_IV = bytes([170, 245, 63, 175, 180, 206, 91, 224, 69, 186, 51, 196, 193, 166, 245, 50]).hex()
MIN_OVERLAP = 0.5      # device activity must cover at least half the class
SAME_START_SECONDS = 120


def log(msg):
    print(msg, flush=True)


# ---------------------------------------------------------------- auth --
def _ci(d, key):
    for k, v in d.items():
        if k.lower() == key.lower():
            return v
    return None


def _p2g_decrypt(b64):
    out = subprocess.run(["openssl", "enc", "-d", "-aes-256-cbc", "-K", P2G_KEY, "-iv", P2G_IV],
                         input=base64.b64decode(b64), capture_output=True, check=True)
    return out.stdout.decode("utf-8")


def load_access_token(data_dir):
    # P2G names it GarminDbDb.json (DbBase appends "Db"); accept either spelling
    paths = sorted(glob.glob(os.path.join(data_dir, "GarminDb*.json")))
    if not paths:
        raise RuntimeError(f"No Garmin login file in {data_dir} ({os.listdir(data_dir)}).")
    with open(paths[0]) as fh:
        db = json.load(fh)

    def walk(o):
        if isinstance(o, dict):
            for k, v in o.items():
                if k.lower() == "nativeoauth2session" and isinstance(v, str) and v:
                    yield v
                else:
                    yield from walk(v)
        elif isinstance(o, list):
            for v in o:
                yield from walk(v)

    for enc in walk(db):
        session = json.loads(_p2g_decrypt(enc))
        slots = _ci(session, "TokenSlots") or []
        if slots:
            token = _ci(slots[0], "Token")
            return _ci(token, "Access_Token")
    raise RuntimeError("No Garmin login found in P2G's data folder. Run the sync with a service ticket first.")


# ------------------------------------------------------------ garmin API --
class Garmin:
    def __init__(self, token):
        self.token = token

    def _req(self, method, path, body=None, headers=None, raw=False):
        h = {"Authorization": f"Bearer {self.token}", "User-Agent": UA, "NK": "NT",
             "origin": "https://sso.garmin.com"}
        h.update(headers or {})
        for attempt in range(4):
            req = urllib.request.Request(API + path, data=body, headers=h, method=method)
            try:
                with urllib.request.urlopen(req, timeout=60) as resp:
                    data = resp.read()
                    if raw:
                        return data
                    return json.loads(data) if data else None
            except urllib.error.HTTPError as e:
                if e.code == 429 and attempt < 3:
                    time.sleep(10 * (attempt + 1))
                    continue
                detail = e.read()[:300].decode("utf-8", "replace")
                raise RuntimeError(f"{method} {path} -> HTTP {e.code}: {detail}") from None

    def activities(self, start_date, end_date):
        q = urllib.parse.urlencode({"startDate": start_date, "endDate": end_date, "limit": 100})
        return self._req("GET", f"/activitylist-service/activities/search/activities?{q}") or []

    def download_fit(self, activity_id):
        data = self._req("GET", f"/download-service/files/activity/{activity_id}", raw=True)
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            name = next(n for n in z.namelist() if n.lower().endswith(".fit"))
            return z.read(name)

    def upload_fit(self, filename, content):
        boundary = uuid.uuid4().hex
        body = (f"--{boundary}\r\nContent-Disposition: form-data; name=\"file\"; filename=\"{filename}\"\r\n"
                f"Content-Type: application/octet-stream\r\n\r\n").encode() + content + f"\r\n--{boundary}--\r\n".encode()
        res = self._req("POST", "/upload-service/upload/.fit", body,
                        {"Content-Type": f"multipart/form-data; boundary={boundary}"})
        result = (res or {}).get("detailedImportResult", {})
        ok = result.get("successes") or []
        if ok:
            return ok[0].get("internalId")
        # Garmin processes some uploads asynchronously; caller looks the activity up instead
        failures = result.get("failures") or []
        if failures:
            raise RuntimeError(f"Garmin rejected the merged upload: {json.dumps(failures)[:400]}")
        return None

    def rename(self, activity_id, name):
        self._req("PUT", f"/activity-service/activity/{activity_id}",
                  json.dumps({"activityId": activity_id, "activityName": name}).encode(),
                  {"Content-Type": "application/json"})

    def delete(self, activity_id):
        self._req("DELETE", f"/activity-service/activity/{activity_id}")


# --------------------------------------------------------------- helpers --
def gmt_to_unix(s):
    return datetime.strptime(s, "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc).timestamp()


def fit_to_unix(ts):
    return ts + FIT_EPOCH


def span(act):
    start = gmt_to_unix(act["startTimeGMT"])
    dur = act.get("elapsedDuration") or act.get("duration") or 0
    return start, start + dur


def title_from_filename(path):
    stem = os.path.splitext(os.path.basename(path))[0]
    workout_id, _, rest = stem.partition("_")
    return workout_id, rest.replace("_", " ").strip()


def norm(s):
    return re.sub(r"[^a-z0-9]", "", (s or "").lower())


def load_state(data_dir):
    path = os.path.join(data_dir, "merge_state.json")
    if os.path.exists(path):
        with open(path) as fh:
            return json.load(fh)
    return {}


def save_state(data_dir, state):
    with open(os.path.join(data_dir, "merge_state.json"), "w") as fh:
        json.dump(state, fh, indent=1, sort_keys=True)


# ------------------------------------------------------------------ main --
def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--data", required=True)
    ap.add_argument("--peloton-fit-dir", required=True)
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    files = sorted(glob.glob(os.path.join(args.peloton_fit_dir, "**", "*.fit"), recursive=True))
    if not files:
        log("No Peloton FIT files from this sync; nothing to merge.")
        return 0

    garmin = Garmin(load_access_token(args.data))
    state = load_state(args.data)
    backups = os.path.join(args.data, "merge_backups")
    os.makedirs(backups, exist_ok=True)
    problems = 0

    for path in files:
        workout_id, file_title = title_from_filename(path)
        try:
            pfit = FitFile.load(path)
            pstart_fit, pend_fit = fitmerge.window(pfit)
            pstart, pend = fit_to_unix(pstart_fit), fit_to_unix(pend_fit)
        except Exception as e:  # noqa: BLE001
            log(f"⚠ {file_title}: could not read Peloton file ({e}); skipped.")
            problems += 1
            continue
        when = datetime.fromtimestamp(pstart, timezone.utc)
        acts = garmin.activities((when - timedelta(days=1)).strftime("%Y-%m-%d"),
                                 (when + timedelta(days=1)).strftime("%Y-%m-%d"))

        # P2G's Peloton-only copies: start with the class and carry its title
        p2g_copies = [a for a in acts
                      if abs(gmt_to_unix(a["startTimeGMT"]) - pstart) <= SAME_START_SECONDS
                      and norm(a.get("activityName")) == norm(file_title)]
        title = p2g_copies[0]["activityName"] if p2g_copies else file_title
        done = state.get(workout_id)

        if done and done.get("status") == "merged":
            extra = [a for a in p2g_copies if a["activityId"] != done.get("merged_activity_id")]
            for a in extra:
                log(f"🧹 {title}: removing a re-uploaded Peloton-only copy ({a['activityId']}).")
                if not args.dry_run:
                    garmin.delete(a["activityId"])
            continue

        # Device recordings overlapping the class (not P2G's copy, not a previous merge)
        candidates = []
        for a in acts:
            if a in p2g_copies:
                continue
            s, e = span(a)
            overlap = min(e, pend) - max(s, pstart)
            # must cover most of the class, and the class most of it (so a long
            # device session spanning several classes is never merged into one)
            if (overlap > 0 and overlap >= MIN_OVERLAP * (pend - pstart)
                    and overlap >= MIN_OVERLAP * max(e - s, 1)):
                candidates.append((overlap, a))
        if not candidates:
            log(f"… {title}: no Garmin device recording found for this class yet; leaving the Peloton copy.")
            continue
        candidates.sort(key=lambda x: -x[0])
        device = candidates[0][1]
        dev_id = device["activityId"]
        log(f"🔗 {title}: merging with '{device.get('activityName')}' ({dev_id}).")

        try:
            dev_raw = garmin.download_fit(dev_id)
            with open(os.path.join(backups, f"{dev_id}_{workout_id}.fit"), "wb") as fh:
                fh.write(dev_raw)
            before = fitmerge.describe(FitFile.parse(dev_raw))
            merged = fitmerge.merge(FitFile.parse(dev_raw), pfit)
            merged_raw = merged.to_bytes()
            after = fitmerge.describe(FitFile.parse(merged_raw))
            log(f"   device fields: {', '.join(before['record_fields'])} (+{before['developer_fields']} Connect IQ)")
            log(f"   merged fields: {', '.join(after['record_fields'])} (+{after['developer_fields']} Connect IQ)")
            log(f"   merged summary: {after['session']}")
            missing = set(before["record_fields"]) - set(after["record_fields"])
            if missing or after["developer_fields"] < before["developer_fields"]:
                raise RuntimeError(f"merge would lose device data ({sorted(missing)}); not uploading")
            if args.dry_run:
                log("   dry run: not uploading or deleting anything.")
                continue

            new_id = garmin.upload_fit(f"{workout_id}_merged.fit", merged_raw)
            if new_id is None:  # async processing: find it by start time
                for _ in range(10):
                    time.sleep(6)
                    for a in garmin.activities(when.strftime("%Y-%m-%d"), when.strftime("%Y-%m-%d")):
                        if (abs(gmt_to_unix(a["startTimeGMT"]) - pstart) <= 5
                                and a["activityId"] != dev_id and a not in p2g_copies):
                            new_id = a["activityId"]
                    if new_id:
                        break
            if not new_id:
                raise RuntimeError("uploaded the merged file but could not find it in Garmin Connect")
            garmin.rename(new_id, title)
            garmin.delete(dev_id)
            for a in p2g_copies:
                garmin.delete(a["activityId"])
            state[workout_id] = {"status": "merged", "merged_activity_id": new_id,
                                 "device_activity_id": dev_id, "title": title,
                                 "merged_at": datetime.now(timezone.utc).isoformat()}
            save_state(args.data, state)
            log(f"✅ {title}: merged into activity {new_id}.")
        except Exception as e:  # noqa: BLE001
            problems += 1
            log(f"❌ {title}: {e}")

    # Keep the last 60 days of backups
    cutoff = time.time() - 60 * 86400
    for f in glob.glob(os.path.join(backups, "*.fit")):
        if os.path.getmtime(f) < cutoff:
            os.remove(f)
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())

#!/usr/bin/env python3
"""Merge each Peloton class with the Garmin device recording of the same workout.

Runs after P2G has downloaded and converted the Peloton workouts (P2G itself no
longer uploads them, except during a monthly service-ticket sign-in). For every
Peloton FIT, it looks in Garmin Connect for an activity recorded by a Garmin
device (watch or band) that overlaps the class. If it finds one it:

  1. downloads the device's original FIT,
  2. merges the Peloton data into it (see fitmerge.py),
  3. uploads the merged file and gives it the Peloton class title,
  4. deletes the device-only activity and any Peloton-only copy.

If there's no device recording, the Peloton workout is uploaded on its own (once),
and merged later if a device recording turns up while the class is still among
the recent workouts the sync downloads.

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
# Garmin Connect has no "Stretching" type; Mobility is its stretching activity.
# FIT can't express it (P2G's flexibility_training lands as Strength), so set it via the API.
FLEXIBILITY_TRAINING = 19   # FIT sub_sport P2G uses for Peloton Stretching classes
GARMIN_TYPE_OVERRIDES = {FLEXIBILITY_TRAINING: ("mobility", 255)}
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


def _p2g_encrypt(text):
    out = subprocess.run(["openssl", "enc", "-aes-256-cbc", "-K", P2G_KEY, "-iv", P2G_IV],
                         input=text.encode("utf-8"), capture_output=True, check=True)
    return base64.b64encode(out.stdout).decode()


def _set_ci(d, key, value):
    for k in list(d):
        if k.lower() == key.lower():
            d[k] = value
            return
    d[key] = value


class TokenStore:
    """P2G's saved Garmin login (GarminDbDb.json). Refreshes it when Garmin says it expired."""

    def __init__(self, data_dir):
        paths = sorted(glob.glob(os.path.join(data_dir, "GarminDb*.json")))  # P2G names it GarminDbDb.json
        if not paths:
            raise RuntimeError(f"No Garmin login file in {data_dir}. Run the sync with a service ticket first.")
        self.path = paths[0]
        with open(self.path) as fh:
            self.db = json.load(fh)
        self.holder, self.key = self._locate(self.db)
        if self.holder is None:
            raise RuntimeError("No Garmin login found in P2G's data folder. Run the sync with a service ticket first.")
        self.session = json.loads(_p2g_decrypt(self.holder[self.key]))
        slots = _ci(self.session, "TokenSlots") or []
        if not slots:
            raise RuntimeError("P2G's Garmin login is empty. Run the sync with a service ticket.")
        self.slot = slots[0]
        self.token = _ci(self.slot, "Token")

    @staticmethod
    def _locate(o):
        if isinstance(o, dict):
            for k, v in o.items():
                if k.lower() == "nativeoauth2session" and isinstance(v, str) and v:
                    return o, k
                h, key = TokenStore._locate(v)
                if h is not None:
                    return h, key
        elif isinstance(o, list):
            for v in o:
                h, key = TokenStore._locate(v)
                if h is not None:
                    return h, key
        return None, None

    @property
    def access_token(self):
        return _ci(self.token, "Access_Token")

    def refresh(self):
        client_id = _ci(self.slot, "ClientId")
        refresh_token = _ci(self.token, "Refresh_Token")
        basic = base64.b64encode(f"{client_id}:".encode()).decode()
        body = urllib.parse.urlencode({"grant_type": "refresh_token", "client_id": client_id,
                                       "refresh_token": refresh_token}).encode()
        req = urllib.request.Request("https://diauth.garmin.com/di-oauth2-service/oauth/token", data=body, method="POST", headers={
            "Authorization": f"Basic {basic}", "Content-Type": "application/x-www-form-urlencoded",
            "User-Agent": "GCM-Android-5.23",
            "x-garmin-user-agent": "com.garmin.android.apps.connectmobile/5.23; ; Google/sdk_gphone64_arm64/google; Android/33; Dalvik/2.1.0",
            "x-garmin-paired-app-version": "10861", "x-garmin-client-platform": "Android",
            "x-app-ver": "10861", "x-lang": "en", "x-gcexperience": "GC5"})
        try:
            with urllib.request.urlopen(req, timeout=60) as resp:
                new = json.loads(resp.read())
        except urllib.error.HTTPError as e:
            raise RuntimeError(f"Garmin login expired and could not be renewed (HTTP {e.code}). "
                               "Run the workflow with a new service ticket.") from None
        now = datetime.now().astimezone()
        _set_ci(self.token, "Access_Token", new["access_token"])
        if new.get("refresh_token"):
            _set_ci(self.token, "Refresh_Token", new["refresh_token"])
        for src, dst in (("expires_in", "Expires_In"), ("refresh_token_expires_in", "Refresh_Token_Expires_In")):
            if new.get(src) is not None:
                _set_ci(self.token, dst, new[src])
        if new.get("expires_in"):
            _set_ci(self.token, "ExpiresAt", (now + timedelta(seconds=new["expires_in"])).isoformat())
        if new.get("refresh_token_expires_in"):
            _set_ci(self.token, "RefreshTokenExpiresAt",
                    (now + timedelta(seconds=new["refresh_token_expires_in"])).isoformat())
        self.holder[self.key] = _p2g_encrypt(json.dumps(self.session))
        with open(self.path, "w") as fh:
            json.dump(self.db, fh, indent=2)
        days = (new.get("refresh_token_expires_in") or 0) / 86400
        log(f"🔑 Renewed the saved Garmin login (new refresh token: {'yes' if new.get('refresh_token') else 'no'}; "
            f"sign-in now good for {days:.0f} more days).")


# ------------------------------------------------------------ garmin API --
class Garmin:
    def __init__(self, store):
        self.store = store
        self.refreshed = False

    def _req(self, method, path, body=None, headers=None, raw=False):
        for attempt in range(4):
            h = {"Authorization": f"Bearer {self.store.access_token}", "User-Agent": UA, "NK": "NT",
                 "origin": "https://sso.garmin.com"}
            h.update(headers or {})
            req = urllib.request.Request(API + path, data=body, headers=h, method=method)
            try:
                with urllib.request.urlopen(req, timeout=60) as resp:
                    data = resp.read()
                    if raw:
                        return data
                    return json.loads(data) if data else None
            except urllib.error.HTTPError as e:
                if e.code == 401 and not self.refreshed:
                    self.refreshed = True
                    self.store.refresh()
                    continue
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

    def set_type(self, activity_id, type_key, type_id):
        self._req("PUT", f"/activity-service/activity/{activity_id}",
                  json.dumps({"activityId": activity_id,
                              "activityTypeDTO": {"typeKey": type_key, "typeId": type_id}}).encode(),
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


def ensure_type(garmin, pfit, activity_id, current_key, title, dry_run):
    """Peloton's activity type rules, including ones FIT files can't express."""
    p_session = pfit.first(fitmerge.SESSION)
    sub = p_session.get(fitmerge.SUB_SPORT) if p_session else None
    want = GARMIN_TYPE_OVERRIDES.get(sub)
    if not want or not activity_id or current_key == want[0]:
        return
    log(f"🏷 {title}: setting activity type to {want[0]} (was {current_key}).")
    if not dry_run:
        garmin.set_type(activity_id, *want)


def upload_and_find(garmin, filename, content, when, pstart, exclude):
    new_id = garmin.upload_fit(filename, content)
    if new_id:
        return new_id
    for _ in range(10):  # Garmin sometimes processes uploads in the background
        time.sleep(6)
        for a in garmin.activities(when.strftime("%Y-%m-%d"), when.strftime("%Y-%m-%d")):
            if abs(gmt_to_unix(a["startTimeGMT"]) - pstart) <= 5 and a["activityId"] not in exclude:
                return a["activityId"]
    return None


# ------------------------------------------------------------------ main --
def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--data", required=True)
    ap.add_argument("--peloton-fit-dir", required=True)
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--remerge", action="store_true",
                    help="redo merges already done (e.g. after the merge rules change)")
    args = ap.parse_args()

    files = sorted(glob.glob(os.path.join(args.peloton_fit_dir, "**", "*.fit"), recursive=True))
    if not files:
        log("No Peloton FIT files from this sync; nothing to merge.")
        return 0

    garmin = Garmin(TokenStore(args.data))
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

        # Activities that are this class: P2G's Peloton-only uploads (and our own
        # earlier merge) start with the class and carry its title.
        copies = [a for a in acts
                  if abs(gmt_to_unix(a["startTimeGMT"]) - pstart) <= SAME_START_SECONDS
                  and norm(a.get("activityName")) == norm(file_title)]
        title = copies[0]["activityName"] if copies else file_title
        rec = state.get(workout_id) or {}
        keeper = rec.get("activity_id") or rec.get("merged_activity_id")
        if keeper not in {a["activityId"] for a in acts}:
            keeper = None  # deleted in Garmin Connect, or never recorded

        def tidy(keep_id):
            for a in copies:
                if a["activityId"] != keep_id:
                    log(f"🧹 {title}: removing an extra Peloton-only copy ({a['activityId']}).")
                    if not args.dry_run:
                        garmin.delete(a["activityId"])

        if rec.get("status") == "merged" and keeper and args.remerge:
            k = next(a for a in acts if a["activityId"] == keeper)
            candidates = [(1, k)]
            copy_ids = {a["activityId"] for a in copies}
            log(f"♻ {title}: redoing the merge with the latest rules.")
        elif rec.get("status") == "merged" and keeper:
            tidy(keeper)
            k = next(a for a in acts if a["activityId"] == keeper)
            ensure_type(garmin, pfit, keeper, (k.get("activityType") or {}).get("typeKey"), title, args.dry_run)
            log(f"✔ {title}: merged activity {keeper}; Garmin training load "
                f"{k.get('activityTrainingLoad')}, aerobic TE {k.get('aerobicTrainingEffect')}, "
                f"anaerobic TE {k.get('anaerobicTrainingEffect')}.")
            continue

        # Device recordings overlapping the class (not a copy of the class itself)
        if not (rec.get("status") == "merged" and keeper and args.remerge):
            candidates = []
            copy_ids = {a["activityId"] for a in copies}
        for a in (acts if not (rec.get("status") == "merged" and keeper and args.remerge) else []):
            if a["activityId"] in copy_ids:
                continue
            s_, e_ = span(a)
            overlap = min(e_, pend) - max(s_, pstart)
            # must cover most of the class, and the class most of it (so a long
            # device session spanning several classes is never merged into one)
            if (overlap > 0 and overlap >= MIN_OVERLAP * (pend - pstart)
                    and overlap >= MIN_OVERLAP * max(e_ - s_, 1)):
                candidates.append((overlap, a))

        try:
            if not candidates:
                if keeper:
                    tidy(keeper)
                    k = next(a for a in acts if a["activityId"] == keeper)
                    ensure_type(garmin, pfit, keeper, (k.get("activityType") or {}).get("typeKey"), title, args.dry_run)
                    continue
                if copies:
                    keep = copies[0]["activityId"]
                    tidy(keep)
                    ensure_type(garmin, pfit, keep, (copies[0].get("activityType") or {}).get("typeKey"), title, args.dry_run)
                    state[workout_id] = {"status": "uploaded", "activity_id": keep, "title": title}
                    save_state(args.data, state)
                    log(f"… {title}: no Garmin device recording found (yet); keeping the Peloton-only activity.")
                    continue
                log(f"⬆ {title}: no Garmin device recording found (yet); uploading the Peloton workout on its own.")
                if args.dry_run:
                    continue
                new_id = upload_and_find(garmin, f"{workout_id}.fit", open(path, "rb").read(), when, pstart, set())
                if new_id:
                    garmin.rename(new_id, title)
                    ensure_type(garmin, pfit, new_id, None, title, args.dry_run)
                state[workout_id] = {"status": "uploaded", "activity_id": new_id, "title": title}
                save_state(args.data, state)
                continue

            candidates.sort(key=lambda x: -x[0])
            device = candidates[0][1]
            dev_id = device["activityId"]
            log(f"🔗 {title}: merging with '{device.get('activityName')}' ({dev_id}).")
            dev_raw = garmin.download_fit(dev_id)
            with open(os.path.join(backups, f"{dev_id}_{workout_id}.fit"), "wb") as fh:
                fh.write(dev_raw)
            before = fitmerge.describe(FitFile.parse(dev_raw))
            merged_raw = fitmerge.merge(FitFile.parse(dev_raw), pfit).to_bytes()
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
            new_id = upload_and_find(garmin, f"{workout_id}_merged.fit", merged_raw, when, pstart,
                                     copy_ids | {dev_id})
            if not new_id:
                raise RuntimeError("uploaded the merged file but could not find it in Garmin Connect")
            garmin.rename(new_id, title)
            ensure_type(garmin, pfit, new_id, None, title, args.dry_run)
            garmin.delete(dev_id)
            for a in copies:
                if a["activityId"] != dev_id:
                    garmin.delete(a["activityId"])
            state[workout_id] = {"status": "merged", "activity_id": new_id, "device_activity_id": dev_id,
                                 "title": title, "merged_at": datetime.now(timezone.utc).isoformat()}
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

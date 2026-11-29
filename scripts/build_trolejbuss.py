"""
Builds trolejbuss/data.json for the "Kurš trolejbuss?" page.

- Downloads the official Rīgas satiksme GTFS timetable
- Finds every trip that goes  FROM_STOP -> TO_STOP  (to uni)  and  TO_STOP -> FROM_STOP  (home)
- Reads the class timetable (.ics) already produced in this repo
- Writes the next DAYS days of departures + classes to trolejbuss/data.json

Settings (environment variables, all optional):
  FROM_STOP   home stop name          (default "Bajāru iela")
  TO_STOP     uni stop name           (default "Ķīpsala")
  ICS_SOURCE  path or URL of the .ics (default: first *.ics file found in the repo)
  GTFS_URL    timetable zip URL       (default: Rīgas satiksme, with data.gov.lv as fallback)
  DAYS        how many days ahead     (default 14)
"""
import base64, csv, io, json, os, sys, unicodedata, urllib.request, zipfile
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

RIGA = ZoneInfo("Europe/Riga")
ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "trolejbuss" / "data.json"

FROM_STOP = os.environ.get("FROM_STOP", "Bajāru iela")
TO_STOP = os.environ.get("TO_STOP", "Ķīpsala")
DAYS = int(os.environ.get("DAYS", "14"))

GTFS_CANDIDATES = [u for u in [
    os.environ.get("GTFS_URL"),
    "https://saraksti.rigassatiksme.lv/riga/gtfs.zip",
] if u]
CKAN_API = ("https://data.gov.lv/dati/api/3/action/package_show"
            "?id=marsrutu-saraksti-rigas-satiksme-sabiedriskajam-transportam")


def log(*a):
    print(*a, file=sys.stderr)


def fetch(url):
    req = urllib.request.Request(url, headers={"User-Agent": "rtu-kalendars-trolejbuss/1.0"})
    with urllib.request.urlopen(req, timeout=120) as r:
        return r.read()


def latest_ckan_zip():
    meta = json.loads(fetch(CKAN_API))
    zips = [r for r in meta["result"]["resources"] if r.get("url", "").lower().endswith(".zip")]
    zips.sort(key=lambda r: r.get("created") or r.get("last_modified") or "", reverse=True)
    return zips[0]["url"] if zips else None


def load_gtfs():
    if os.environ.get("GTFS_FILE"):  # local file, for testing
        return zipfile.ZipFile(os.environ["GTFS_FILE"])
    urls = list(GTFS_CANDIDATES)
    try:
        u = latest_ckan_zip()
        if u:
            urls.append(u)
    except Exception as e:
        log("data.gov.lv lookup failed:", e)
    for u in urls:
        try:
            data = fetch(u)
            z = zipfile.ZipFile(io.BytesIO(data))
            z.getinfo("stop_times.txt")
            log("GTFS from", u)
            return z
        except Exception as e:
            log("GTFS failed from", u, "-", e)
    sys.exit("Could not download the GTFS timetable")


def rows(z, name):
    if name not in z.namelist():
        return []
    with z.open(name) as f:
        yield from csv.DictReader(io.TextIOWrapper(f, encoding="utf-8-sig"))


def norm(s):
    s = unicodedata.normalize("NFKD", s or "").encode("ascii", "ignore").decode()
    return " ".join(s.lower().replace(".", " ").split())


def stop_ids(z, name):
    target = norm(name)
    exact = {r["stop_id"] for r in rows(z, "stops.txt") if norm(r["stop_name"]) == target}
    if exact:
        return exact
    return {r["stop_id"] for r in rows(z, "stops.txt") if norm(r["stop_name"]).startswith(target)}


def hms_to_min(t):
    h, m, *_ = t.strip().split(":")
    return int(h) * 60 + int(m)


def active_services(z, day):
    wd = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"][day.weekday()]
    ds = day.strftime("%Y%m%d")
    active = {r["service_id"] for r in rows(z, "calendar.txt")
              if r["start_date"] <= ds <= r["end_date"] and r[wd] == "1"}
    for r in rows(z, "calendar_dates.txt"):
        if r["date"] == ds:
            (active.add if r["exception_type"] == "1" else active.discard)(r["service_id"])
    return active


ROUTE_KIND = {"0": "tramvajs", "900": "tramvajs", "3": "autobuss", "700": "autobuss",
              "11": "trolejbuss", "800": "trolejbuss"}


def build_departures(z):
    a_ids, b_ids = stop_ids(z, FROM_STOP), stop_ids(z, TO_STOP)
    if not a_ids or not b_ids:
        sys.exit(f"Stop not found in GTFS: {FROM_STOP if not a_ids else TO_STOP}")

    routes = {r["route_id"]: (r["route_short_name"], ROUTE_KIND.get(r["route_type"], "autobuss"))
              for r in rows(z, "routes.txt")}
    trips = {r["trip_id"]: (r["route_id"], r["service_id"]) for r in rows(z, "trips.txt")}

    seen = {}  # trip_id -> {"a": (seq, minutes), "b": (seq, minutes)}
    for r in rows(z, "stop_times.txt"):
        sid = r["stop_id"]
        key = "a" if sid in a_ids else "b" if sid in b_ids else None
        if key:
            t = r["departure_time"] or r["arrival_time"]
            seen.setdefault(r["trip_id"], {})[key] = (int(r["stop_sequence"]), hms_to_min(t))

    patterns = []  # (direction, route, kind, service, dep_min, arr_min)
    for tid, s in seen.items():
        if "a" not in s or "b" not in s or tid not in trips:
            continue
        route_id, service = trips[tid]
        name, kind = routes.get(route_id, ("?", "autobuss"))
        if s["a"][0] < s["b"][0]:
            patterns.append(("uz_rtu", name, kind, service, s["a"][1], s["b"][1]))
        else:
            patterns.append(("uz_majam", name, kind, service, s["b"][1], s["a"][1]))

    today = datetime.now(RIGA).date()
    out = {"uz_rtu": [], "uz_majam": []}
    for d in range(-1, DAYS):  # -1: trips after midnight belong to yesterday's service
        day = today + timedelta(days=d)
        services = active_services(z, day)
        midnight = datetime(day.year, day.month, day.day, tzinfo=RIGA)
        for direction, name, kind, service, dep, arr in patterns:
            if service not in services:
                continue
            dep_dt = midnight + timedelta(minutes=dep)
            if dep_dt.date() < today:
                continue
            out[direction].append({
                "r": name, "k": kind,
                "dep": dep_dt.isoformat(timespec="minutes"),
                "arr": (midnight + timedelta(minutes=arr)).isoformat(timespec="minutes"),
            })
    for v in out.values():
        v.sort(key=lambda x: x["dep"])
        # drop exact duplicates (same route + time, e.g. overlapping feed periods)
        uniq, keys = [], set()
        for x in v:
            k = (x["r"], x["dep"])
            if k not in keys:
                keys.add(k)
                uniq.append(x)
        v[:] = uniq
    return out


def load_ics_bytes():
    src = os.environ.get("ICS_SOURCE")
    if src and src.startswith("http"):
        return fetch(src)
    if src:
        return (ROOT / src).read_bytes()
    found = sorted(p for p in ROOT.rglob("*.ics") if ".git" not in p.parts)
    if not found:
        sys.exit("No .ics file found in the repo; set ICS_SOURCE")
    log("Classes from", found[0].relative_to(ROOT))
    return found[0].read_bytes()


def build_classes():
    import icalendar, recurring_ical_events
    cal = icalendar.Calendar.from_ical(load_ics_bytes())
    now = datetime.now(RIGA)
    events = recurring_ical_events.of(cal).between(now - timedelta(hours=12), now + timedelta(days=DAYS))
    out = []
    for e in events:
        start, end = e.get("DTSTART").dt, e.get("DTEND").dt if e.get("DTEND") else None
        if not isinstance(start, datetime):
            continue  # all-day events are not classes
        start = (start if start.tzinfo else start.replace(tzinfo=RIGA)).astimezone(RIGA)
        end = (end if end and end.tzinfo else (end or start).replace(tzinfo=RIGA)).astimezone(RIGA)
        out.append({"title": str(e.get("SUMMARY", "Nodarbība")),
                    "loc": str(e.get("LOCATION", "")),
                    "start": start.isoformat(timespec="minutes"),
                    "end": end.isoformat(timespec="minutes")})
    out.sort(key=lambda x: x["start"])
    return out


def main():
    z = load_gtfs()
    data = {
        "generated": datetime.now(RIGA).isoformat(timespec="minutes"),
        "from": FROM_STOP, "to": TO_STOP,
        "classes": build_classes(),
        **build_departures(z),
    }
    OUT.parent.mkdir(parents=True, exist_ok=True)
    (OUT.parent / "icon.png").write_bytes(base64.b64decode(ICON_PNG))
    OUT.write_text(json.dumps(data, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    log(f"OK: {len(data['classes'])} classes, {len(data['uz_rtu'])} trips to RTU, "
        f"{len(data['uz_majam'])} trips home")


# home-screen icon (blue "12")
ICON_PNG = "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"


if __name__ == "__main__":
    main()

import argparse
import json
import math
import multiprocessing as mp
import os
import pathlib
import subprocess
import time
import urllib.parse
import urllib.request
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from PIL import Image, ImageChops, ImageDraw, ImageEnhance, ImageFilter, ImageFont, ImageOps

WIDTH, HEIGHT = 1080, 1920

FONT_BOLD = "/usr/share/fonts/truetype/ubuntu/Ubuntu-B.ttf"
FONT_SERIF = "/usr/share/fonts/truetype/dejavu/DejaVuSerif-Bold.ttf"
if not os.path.exists(FONT_BOLD):
	FONT_BOLD = "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"
if not os.path.exists(FONT_SERIF):
	FONT_SERIF = FONT_BOLD

PALETTE = [
	((34, 211, 238), (165, 243, 252)),   # Cyan
	((56, 189, 248), (186, 230, 253)),   # Sky
	((52, 211, 153), (167, 243, 208)),   # Emerald
	((251, 146, 60), (254, 215, 170)),   # Orange
	((167, 139, 250), (221, 214, 254)),  # Violet
	((244, 63, 94), (254, 205, 211)),    # Rose
]

MAP_STYLES = ("sat_osm", "sat_pure", "dark_osm", "light_osm", "topo_map")

_G = {}


def parse_latlng(val):
	if isinstance(val, dict):
		if "latitudeE7" in val and "longitudeE7" in val:
			return val["latitudeE7"] / 1e7, val["longitudeE7"] / 1e7
		val = val.get("latLng", "")
	s = str(val).replace("°", "").replace("geo:", "").strip()
	lat, lng = [float(x.strip()) for x in s.split(",")[:2]]
	return lat, lng


def _iso_from_ms(ms_str):
	sec = int(ms_str) / 1000.0
	return datetime.fromtimestamp(sec, tz=timezone.utc).isoformat()


def haversine_km(lat1, lon1, lat2, lon2):
	r = 6371.0
	p1, p2 = math.radians(lat1), math.radians(lat2)
	dp = math.radians(lat2 - lat1)
	dl = math.radians(lon2 - lon1)
	a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
	return 2 * r * math.atan2(math.sqrt(a), math.sqrt(1 - a))


def latlng_to_world_px(lat, lng, zoom):
	lat = max(-85.05112878, min(85.05112878, lat))
	n = 2.0**zoom * 256.0
	x = (lng + 180.0) / 360.0 * n
	lat_rad = math.radians(lat)
	y = (1.0 - math.log(math.tan(lat_rad) + 1.0 / math.cos(lat_rad)) / math.pi) / 2.0 * n
	return x, y


def style_map_tile(primary_img, aux_img, map_style):
	if map_style == "light_osm":
		return primary_img
	if map_style == "sat_pure":
		img = ImageEnhance.Color(primary_img).enhance(1.08)
		img = ImageEnhance.Brightness(img).enhance(0.84)
		return ImageEnhance.Contrast(img).enhance(1.08)
	if map_style == "topo_map":
		img = ImageEnhance.Color(primary_img).enhance(1.12)
		img = ImageEnhance.Brightness(img).enhance(0.92)
		return ImageEnhance.Contrast(img).enhance(1.06)
	if map_style == "dark_osm":
		inv = ImageOps.invert(primary_img)
		r, g, b = inv.split()
		hue_shifted = Image.merge("RGB", (b, g, r))
		hue_shifted = ImageEnhance.Color(hue_shifted).enhance(0.55)
		lut = [min(255, int(24 + (v / 255.0) ** 0.86 * 231)) for v in range(256)]
		hue_shifted = hue_shifted.point(lut * 3)
		return ImageEnhance.Contrast(hue_shifted).enhance(1.06)

	or_, og, ob = aux_img.split()
	max_rb = ImageChops.lighter(or_, ob)
	green_excess = ImageChops.subtract(og, max_rb).point(lambda v: 255 if v >= 5 else 0)
	bright_area = or_.point(lambda v: 255 if v > 120 else 0)
	forest_mask = ImageChops.multiply(green_excess, bright_area)
	clean_osm = Image.composite(Image.new("RGB", aux_img.size, (242, 239, 233)), aux_img, forest_mask)

	sat_dark = ImageEnhance.Color(primary_img).enhance(1.05)
	sat_dark = ImageEnhance.Brightness(sat_dark).enhance(0.66)
	sat_dark = ImageEnhance.Contrast(sat_dark).enhance(1.14)

	inv = ImageOps.invert(clean_osm)
	r, g, b = inv.split()
	osm_dark = Image.merge("RGB", (b, g, r))
	osm_pop = ImageEnhance.Color(osm_dark).enhance(1.75)
	lut = [min(255, int((v / 255.0) ** 0.76 * 255)) for v in range(256)]
	osm_pop = osm_pop.point(lut * 3)
	osm_pop = ImageEnhance.Contrast(osm_pop).enhance(1.22)

	base = Image.blend(sat_dark, osm_pop, 0.18)
	road_boost = ImageEnhance.Brightness(osm_pop).enhance(1.08)
	return ImageChops.lighter(base, road_boost)


def _download_file(args):
	url, path, headers = args
	if path.exists() and path.stat().st_size > 100:
		return
	for attempt in range(3):
		try:
			req = urllib.request.Request(url, headers=headers)
			with urllib.request.urlopen(req, timeout=15) as resp:
				path.write_bytes(resp.read())
			return
		except Exception:
			time.sleep(0.3 * (attempt + 1))


def reverse_geocode_cached(lat, lng, cache_file: pathlib.Path):
	cache = {}
	if cache_file.exists():
		try:
			cache = json.loads(cache_file.read_text())
		except Exception:
			cache = {}

	key = f"{lat:.2f},{lng:.2f}"
	fallback = f"{lat:.2f}, {lng:.2f}"
	if key in cache and cache[key] and cache[key] != fallback:
		return cache[key]

	name = None
	headers = {"User-Agent": "TimelineReelStudio/1.2 (https://github.com/Dipeshrvl/TimeLIne_Video)"}

	# 1) BigDataCloud (cloud-IP friendly, no strict datacenter blocks)
	try:
		bdc_url = "https://api.bigdatacloud.net/data/reverse-geocode-client?" + urllib.parse.urlencode({
			"latitude": f"{lat:.5f}",
			"longitude": f"{lng:.5f}",
			"localityLanguage": "en",
		})
		req = urllib.request.Request(bdc_url, headers=headers)
		with urllib.request.urlopen(req, timeout=8) as resp:
			d = json.loads(resp.read())
		raw = d.get("city") or d.get("locality") or d.get("principalSubdivision") or ""
		if raw:
			name = raw.replace(" Taluka", "").replace("Taluka", "").replace(" District", "").strip()
	except Exception:
		pass

	# 2) Nominatim fallback
	if not name:
		try:
			nom_url = "https://nominatim.openstreetmap.org/reverse?" + urllib.parse.urlencode({
				"lat": f"{lat:.5f}",
				"lon": f"{lng:.5f}",
				"format": "json",
				"zoom": "12",
				"accept-language": "en",
			})
			req = urllib.request.Request(nom_url, headers=headers)
			with urllib.request.urlopen(req, timeout=8) as resp:
				d = json.loads(resp.read())
			addr = d.get("address", {})
			raw = (
				addr.get("city")
				or addr.get("town")
				or addr.get("municipality")
				or addr.get("county")
				or addr.get("village")
				or addr.get("state_district")
				or addr.get("state")
				or d.get("display_name", "").split(",")[0]
			)
			if raw:
				name = raw.replace(" Taluka", "").replace("Taluka", "").replace(" District", "").strip()
		except Exception:
			pass

	# 3) Photon (Komoot) fallback
	if not name:
		try:
			ph_url = "https://photon.komoot.io/reverse?" + urllib.parse.urlencode({
				"lat": f"{lat:.5f}",
				"lon": f"{lng:.5f}",
			})
			req = urllib.request.Request(ph_url, headers=headers)
			with urllib.request.urlopen(req, timeout=8) as resp:
				d = json.loads(resp.read())
			feats = d.get("features", [])
			if feats:
				props = feats[0].get("properties", {})
				raw = props.get("city") or props.get("town") or props.get("village") or props.get("county") or props.get("state") or props.get("name") or ""
				if raw:
					name = raw.replace(" Taluka", "").replace("Taluka", "").replace(" District", "").strip()
		except Exception:
			pass

	if not name:
		return fallback

	cache[key] = name
	cache_file.parent.mkdir(parents=True, exist_ok=True)
	cache_file.write_text(json.dumps(cache, indent=2))
	return name


def _extract_universal_events(data, year_prefix):
	"""Support Google Maps Timeline.json (semanticSegments), Semantic Location History (timelineObjects), and Records.json (locations)."""
	active_days = set()
	hours_on_road = 0.0
	pts = []
	visits = []  # (ts, lat, lng, dur_min)

	# Format 1: Modern On-device Timeline.json (semanticSegments)
	for s in data.get("semanticSegments", []):
		st, et = s.get("startTime", ""), s.get("endTime", "")
		if not st.startswith(year_prefix):
			continue
		active_days.add(st[:10])
		dur_hr = 0.0
		try:
			dur_hr = max(0.0, (datetime.fromisoformat(et) - datetime.fromisoformat(st)).total_seconds() / 3600.0)
		except Exception:
			pass
		if "activity" in s:
			hours_on_road += dur_hr

		if "timelinePath" in s:
			for p in s["timelinePath"]:
				pts.append((p["time"], *parse_latlng(p["point"])))
		elif "activity" in s:
			act = s["activity"]
			if "start" in act:
				pts.append((st, *parse_latlng(act["start"])))
			if "end" in act:
				pts.append((et, *parse_latlng(act["end"])))
		elif "visit" in s:
			loc = s["visit"].get("topCandidate", {}).get("placeLocation")
			if loc:
				la, ln = parse_latlng(loc)
				pts.append((st, la, ln))
				visits.append((st, la, ln, dur_hr * 60.0))

	# Format 2: Legacy Google Takeout Semantic Location History (timelineObjects)
	for obj in data.get("timelineObjects", []):
		if "activitySegment" in obj:
			act = obj["activitySegment"]
			dur = act.get("duration", {})
			st = dur.get("startTimestamp") or (dur.get("startTimestampMs") and _iso_from_ms(dur["startTimestampMs"])) or ""
			et = dur.get("endTimestamp") or (dur.get("endTimestampMs") and _iso_from_ms(dur["endTimestampMs"])) or ""
			if not st.startswith(year_prefix):
				continue
			active_days.add(st[:10])
			try:
				hours_on_road += max(0.0, (datetime.fromisoformat(et.replace("Z", "+00:00")) - datetime.fromisoformat(st.replace("Z", "+00:00"))).total_seconds() / 3600.0)
			except Exception:
				pass
			if "startLocation" in act and ("latitudeE7" in act["startLocation"]):
				pts.append((st, *parse_latlng(act["startLocation"])))
			for wp in act.get("waypointPath", {}).get("waypoints", []):
				if "latE7" in wp:
					pts.append((st, wp["latE7"] / 1e7, wp["lngE7"] / 1e7))
			for rp in act.get("simplifiedRawPath", {}).get("points", []):
				ts = rp.get("timestamp") or st
				if "latE7" in rp:
					pts.append((ts, rp["latE7"] / 1e7, rp["lngE7"] / 1e7))
			if "endLocation" in act and ("latitudeE7" in act["endLocation"]):
				pts.append((et or st, *parse_latlng(act["endLocation"])))
		elif "placeVisit" in obj:
			pv = obj["placeVisit"]
			dur = pv.get("duration", {})
			st = dur.get("startTimestamp") or (dur.get("startTimestampMs") and _iso_from_ms(dur["startTimestampMs"])) or ""
			et = dur.get("endTimestamp") or (dur.get("endTimestampMs") and _iso_from_ms(dur["endTimestampMs"])) or ""
			if not st.startswith(year_prefix):
				continue
			active_days.add(st[:10])
			loc = pv.get("location", {})
			if "latitudeE7" in loc:
				la, ln = parse_latlng(loc)
				dur_min = 30.0
				try:
					dur_min = max(0.0, (datetime.fromisoformat(et.replace("Z", "+00:00")) - datetime.fromisoformat(st.replace("Z", "+00:00"))).total_seconds() / 60.0)
				except Exception:
					pass
				pts.append((st, la, ln))
				visits.append((st, la, ln, dur_min))

	# Format 3: Raw Takeout Records.json (locations array)
	if not pts and data.get("locations"):
		for loc in data["locations"]:
			ts = loc.get("timestamp") or (loc.get("timestampMs") and _iso_from_ms(loc["timestampMs"])) or ""
			if not ts.startswith(year_prefix):
				continue
			if "latitudeE7" in loc and "longitudeE7" in loc:
				active_days.add(ts[:10])
				pts.append((ts, loc["latitudeE7"] / 1e7, loc["longitudeE7"] / 1e7))

	pts.sort(key=lambda x: x[0])
	return pts, visits, active_days, hours_on_road


def list_years(timeline_path):
	with open(timeline_path) as f:
		data = json.load(f)
	years = set()
	for s in data.get("semanticSegments", []):
		st = s.get("startTime", "")
		if len(st) >= 4 and st[:4].isdigit():
			years.add(st[:4])
	for obj in data.get("timelineObjects", []):
		d = obj.get("activitySegment") or obj.get("placeVisit") or {}
		dur = d.get("duration", {})
		st = dur.get("startTimestamp") or (dur.get("startTimestampMs") and _iso_from_ms(dur["startTimestampMs"])) or ""
		if len(st) >= 4 and st[:4].isdigit():
			years.add(st[:4])
	for loc in data.get("locations", []):
		st = loc.get("timestamp") or (loc.get("timestampMs") and _iso_from_ms(loc["timestampMs"])) or ""
		if len(st) >= 4 and st[:4].isdigit():
			years.add(st[:4])
	return sorted(years, reverse=True)


def detect_home(data, pts, visits, home_lat=None, home_lng=None):
	if home_lat is not None and home_lng is not None:
		return home_lat, home_lng
	fps = data.get("userLocationProfile", {}).get("frequentPlaces", [])
	home_fp = next((fp for fp in fps if fp.get("label") == "HOME"), None)
	if home_fp and home_fp.get("placeLocation"):
		return parse_latlng(home_fp["placeLocation"])
	if fps and fps[0].get("placeLocation"):
		return parse_latlng(fps[0]["placeLocation"])
	if visits:
		c = Counter((round(la, 2), round(ln, 2)) for _, la, ln, _ in visits)
		top = c.most_common(1)[0][0]
		return float(top[0]), float(top[1])
	if pts:
		c = Counter((round(la, 2), round(ln, 2)) for _, la, ln in pts)
		top = c.most_common(1)[0][0]
		return float(top[0]), float(top[1])
	raise RuntimeError("Could not detect HOME coordinates from uploaded Timeline JSON.")


def load_timeline_trips(timeline_path, year, home_radius_km, min_trip_km, cache_dir: pathlib.Path, home_lat=None, home_lng=None):
	with open(timeline_path) as f:
		data = json.load(f)

	pts, visits, active_days, hours_on_road = _extract_universal_events(data, str(year))
	if not pts:
		raise RuntimeError(f"No timeline points found for year {year}.")

	hlat, hlng = detect_home(data, pts, visits, home_lat, home_lng)

	raw_trips, in_t, curr = [], False, []
	for ts, la, ln in pts:
		d = haversine_km(hlat, hlng, la, ln)
		if not in_t and d > home_radius_km:
			in_t = True
			curr = [(ts, la, ln, d)]
		elif in_t:
			if d <= home_radius_km:
				raw_trips.append(curr)
				in_t = False
				curr = []
			else:
				curr.append((ts, la, ln, d))
	if in_t and curr:
		raw_trips.append(curr)

	geo_cache = cache_dir / "places_cache.json"
	visit_counts = Counter((round(la, 2), round(ln, 2)) for _, la, ln, dur in visits if haversine_km(hlat, hlng, la, ln) > home_radius_km and dur >= 15.0)
	selected = []
	stop_candidates = []  # (name, lat, lng, color, trip_id, priority_score)

	for tr in raw_trips:
		filtered = [tr[0]]
		for i in range(1, len(tr) - 1):
			d_prev = haversine_km(filtered[-1][1], filtered[-1][2], tr[i][1], tr[i][2])
			d_next = haversine_km(tr[i][1], tr[i][2], tr[i + 1][1], tr[i + 1][2])
			d_skip = haversine_km(filtered[-1][1], filtered[-1][2], tr[i + 1][1], tr[i + 1][2])
			if d_prev > 30.0 and d_next > 30.0 and d_skip < 15.0:
				continue
			filtered.append(tr[i])
		filtered.append(tr[-1])

		cleaned = [filtered[0]]
		for pt in filtered[1:]:
			if haversine_km(cleaned[-1][1], cleaned[-1][2], pt[1], pt[2]) >= 0.15:
				cleaned.append(pt)
		if cleaned[-1] != filtered[-1]:
			cleaned.append(filtered[-1])

		cum = [0.0]
		for i in range(1, len(cleaned)):
			cum.append(cum[-1] + haversine_km(cleaned[i - 1][1], cleaned[i - 1][2], cleaned[i][1], cleaned[i][2]))

		if len(cleaned) < 5 or cum[-1] < min_trip_km:
			continue

		latlngs = [(p[1], p[2]) for p in cleaned]
		far_pt = max(cleaned, key=lambda x: x[3])
		dest_name = reverse_geocode_cached(far_pt[1], far_pt[2], geo_cache)
		max_d = far_pt[3]
		base_span = max(0.54, min(3.8, max_d / 160.0 + 0.42))
		col_idx = len(selected) % len(PALETTE)
		color, core = PALETTE[col_idx]
		if max_d >= 200:
			color, core = PALETTE[-1]

		trip_id = len(selected) + 1
		month_lbl = datetime.fromisoformat(cleaned[0][0][:19]).strftime("%b %Y").upper()
		selected.append({
			"id": trip_id,
			"dest": dest_name,
			"far_latlng": (far_pt[1], far_pt[2]),
			"max_from_home": max_d,
			"month_lbl": month_lbl,
			"start_date": cleaned[0][0][:10],
			"end_date": cleaned[-1][0][:10],
			"color": color,
			"core": core,
			"span": base_span,
			"points": latlngs,
			"times": [p[0] for p in cleaned],
			"cum_km": cum,
			"total_km": cum[-1],
		})

		# Always add trip's primary destination + major intermediate visits within this trip's timeframe
		v_score = visit_counts.get((round(far_pt[1], 2), round(far_pt[2], 2)), 1)
		stop_candidates.append((dest_name, far_pt[1], far_pt[2], color, trip_id, 5000.0 + cum[-1] + v_score * 25.0))

		t_start, t_end = cleaned[0][0][:19], cleaned[-1][0][:19]
		for v_ts, v_la, v_ln, v_dur in visits:
			if t_start <= v_ts[:19] <= t_end and v_dur >= 20.0 and haversine_km(hlat, hlng, v_la, v_ln) > home_radius_km:
				# Skip if very close to primary dest already added
				if haversine_km(v_la, v_ln, far_pt[1], far_pt[2]) < 10.0:
					continue
				v_name = reverse_geocode_cached(v_la, v_ln, geo_cache)
				vc = visit_counts.get((round(v_la, 2), round(v_ln, 2)), 1)
				stop_candidates.append((v_name, v_la, v_ln, color, trip_id, v_dur + vc * 15.0))

	if not selected:
		raise RuntimeError(f"No trips matched year={year}, min_trip_km={min_trip_km}, home_radius_km={home_radius_km}.")

	# Keep EVERY distinct city/town (only dedup exact same city name within 18 km, keeping highest priority & earliest trip discovery!)
	by_name = {}
	for name, la, ln, col, tid, score in stop_candidates:
		key = name.lower().strip()
		if key not in by_name:
			by_name[key] = [name, la, ln, col, tid, score]
		else:
			# Update score & keep earliest trip_id when discovered, or refine coordinates if higher score
			by_name[key][4] = min(by_name[key][4], tid)
			if score > by_name[key][5]:
				by_name[key][1], by_name[key][2], by_name[key][3], by_name[key][5] = la, ln, col, score

	# Sort by importance descending so screen-space collision keeps most important landmarks visible at finale,
	# while close-follow frames show ALL towns comfortably separated on zoomed map!
	landmarks = sorted(
		[(v[0], v[1], v[2], v[3], v[4], v[5]) for v in by_name.values()],
		key=lambda x: x[5],
		reverse=True,
	)

	stats = {
		"hours_on_road": round(hours_on_road),
		"days": len(active_days),
		"trips_count": len(selected),
		"total_km": round(sum(t["total_km"] for t in selected), 1),
		"home_masked_radius_km": home_radius_km,
	}
	return selected, landmarks, stats


def build_schedule(trips, finale_zoom_start):
	weights = [26.0 + (t["total_km"] ** 0.85) * 0.65 for t in trips]
	gap = 5 if len(trips) <= 20 else 2
	usable = max(60, finale_zoom_start - 5 - gap * max(0, len(trips) - 1))
	scale = usable / sum(weights)
	sched = []
	cur = 0
	for w in weights:
		dur = max(14, int(round(w * scale)))
		sf = cur
		ef = min(finale_zoom_start - 5, sf + dur)
		sched.append((sf, ef))
		cur = ef + gap
	sched[-1] = (sched[-1][0], finale_zoom_start - 5)
	return sched


def compute_geo_bounds(trips):
	all_lats = [p[0] for tr in trips for p in tr["points"]]
	all_lngs = [p[1] for tr in trips for p in tr["points"]]
	min_la, max_la = min(all_lats), max(all_lats)
	min_ln, max_ln = min(all_lngs), max(all_lngs)

	# Exact Mercator world-pixel box (works accurately at ANY latitude worldwide!)
	wx0, _ = latlng_to_world_px(min_la, min_ln, 0)
	wx1, _ = latlng_to_world_px(max_la, max_ln, 0)
	_, wy0 = latlng_to_world_px(max_la, min_ln, 0)  # north (smaller y)
	_, wy1 = latlng_to_world_px(min_la, max_ln, 0)  # south (larger y)

	span_wx = max(0.35, wx1 - wx0)
	span_wy = max(0.55, wy1 - wy0)
	# Fit vertical travel corridor cleanly inside [y=500..1770] (~66% height, keeping top finale stats unobstructed)
	req_wy_total = span_wy / 0.64
	req_wx_total = max(span_wx * 1.45, req_wy_total * (WIDTH / HEIGHT))
	cam_full_span = max(2.2, min(175.0, req_wx_total * (360.0 / 256.0)))

	# Shift center slightly north in world-y so route midpoint sits around y=1135 instead of y=960
	wy_center = (wy0 + wy1) / 2.0 - req_wy_total * 0.085
	lat_rad = math.atan(math.sinh(math.pi * (1.0 - 2.0 * (wy_center / 256.0))))
	cam_full_lat = max(-78.0, min(78.0, math.degrees(lat_rad)))
	cam_full_lng = (min_ln + max_ln) / 2.0

	# Derive geographic bounds directly from camera viewport + generous margin so ZERO black borders can ever appear
	half_wx = (cam_full_span * (256.0 / 360.0)) * 0.58
	half_wy = half_wx * (HEIGHT / WIDTH)
	north_y = max(2.0, wy_center - half_wy)
	south_y = min(254.0, wy_center + half_wy)
	b_max_la = math.degrees(math.atan(math.sinh(math.pi * (1.0 - 2.0 * (north_y / 256.0)))))
	b_min_la = math.degrees(math.atan(math.sinh(math.pi * (1.0 - 2.0 * (south_y / 256.0)))))
	b_min_ln = max(-179.5, min(min_ln - 2.6, cam_full_lng - cam_full_span * 0.62))
	b_max_ln = min(179.5, max(max_ln + 2.6, cam_full_lng + cam_full_span * 0.62))

	bounds = (max(-82.0, b_min_la), min(82.0, b_max_la), b_min_ln, b_max_ln)

	overview_zoom = 10
	for z in (10, 9, 8, 7, 6, 5, 4, 3):
		zx0, zy1 = latlng_to_world_px(bounds[0], bounds[2], z)
		zx1, zy0 = latlng_to_world_px(bounds[1], bounds[3], z)
		cols = int(zx1 // 256) - int(zx0 // 256) + 1
		rows = int(zy1 // 256) - int(zy0 // 256) + 1
		if cols * rows <= 480:
			overview_zoom = z
			break

	return bounds, (cam_full_lat, cam_full_lng, cam_full_span), overview_zoom


def ease_in_out(t):
	t = max(0.0, min(1.0, t))
	return t * t * (3.0 - 2.0 * t)


def ease_out_cubic(t):
	t = max(0.0, min(1.0, t))
	return 1.0 - (1.0 - t) ** 3


def interpolate_trip(trip, progress):
	progress = max(0.0, min(1.0, progress))
	pts = trip["points"]
	times = trip["times"]
	cum = trip["cum_km"]
	target_km = trip["total_km"] * progress

	visible = [pts[0]]
	dot = pts[0]
	cur_time = times[0]
	for i in range(1, len(pts)):
		if cum[i] <= target_km:
			visible.append(pts[i])
			dot = pts[i]
			cur_time = times[i]
		else:
			seg_len = cum[i] - cum[i - 1]
			frac = (target_km - cum[i - 1]) / seg_len if seg_len > 0 else 0.0
			la = pts[i - 1][0] + (pts[i][0] - pts[i - 1][0]) * frac
			ln = pts[i - 1][1] + (pts[i][1] - pts[i - 1][1]) * frac
			dot = (la, ln)
			cur_time = times[i - 1]
			visible.append(dot)
			break
	return visible, dot, target_km, cur_time


def format_date_human(iso_ts):
	try:
		dt = datetime.fromisoformat(iso_ts[:19])
		return f"{dt.day} {dt.strftime('%b %Y').upper()}"
	except Exception:
		return iso_ts[:10]


def precompute_cameras(trips, schedules, total_frames, fin_start, fin_end, bounds, cam_full):
	b_min_la, b_max_la, b_min_ln, b_max_ln = bounds
	raw_cams = []
	for f in range(total_frames):
		if f >= fin_end:
			raw_cams.append(cam_full)
			continue
		active_idx = None
		prog = 0.0
		for idx, (sf, ef) in enumerate(schedules):
			if sf <= f <= ef:
				active_idx = idx
				prog = (f - sf) / max(1, (ef - sf))
				break
		if active_idx is None:
			prev_idx = 0
			for idx, (sf, ef) in enumerate(schedules):
				if f > ef:
					prev_idx = idx
			la, ln = trips[prev_idx]["points"][-1]
			sp = trips[prev_idx]["span"]
			la = max(b_min_la + 0.35 + sp * 0.85, min(b_max_la - 0.35 - sp * 0.85, la))
			ln = max(b_min_ln + sp * 0.52, min(b_max_ln - sp * 0.52, ln))
			raw_cams.append((la, ln, sp))
		else:
			tr = trips[active_idx]
			_, dot, _, _ = interpolate_trip(tr, min(1.0, prog + 0.015))
			base_span = tr["span"]
			if tr["max_from_home"] > 150 or tr["total_km"] > 500:
				arc = math.sin(math.pi * prog)
				span = min(cam_full[2] * 0.88, base_span + base_span * 0.45 * arc)
			else:
				span = base_span
			if f < 18:
				u = ease_out_cubic(f / 18.0)
				span = 0.88 + (span - 0.88) * u
			cla = max(b_min_la + 0.35 + span * 0.85, min(b_max_la - 0.35 - span * 0.85, dot[0]))
			cln = max(b_min_ln + span * 0.52, min(b_max_ln - span * 0.52, dot[1]))
			raw_cams.append((cla, cln, span))

	smoothed = []
	win = 20
	for f in range(total_frames):
		i0, i1 = max(0, f - win), min(total_frames - 1, f + win)
		sl = raw_cams[i0 : i1 + 1]
		c_la = sum(x[0] for x in sl) / len(sl)
		c_ln = sum(x[1] for x in sl) / len(sl)
		c_sp = sum(x[2] for x in sl) / len(sl)
		if f >= fin_start:
			u = ease_in_out((f - fin_start) / max(1, (fin_end - fin_start)))
			c_la = c_la + (cam_full[0] - c_la) * u
			c_ln = c_ln + (cam_full[1] - c_ln) * u
			c_sp = c_sp + (cam_full[2] - c_sp) * u
		smoothed.append((c_la, c_ln, c_sp))
	return smoothed


def _tile_urls_for_style(map_style, zoom, tx, ty):
	if map_style == "sat_osm":
		return (
			f"https://server.arcgisonline.com/ArcGIS/rest/services/World_Imagery/MapServer/tile/{zoom}/{ty}/{tx}",
			f"https://tile.openstreetmap.org/{zoom}/{tx}/{ty}.png",
			f"sat_{zoom}",
			f"osm_{zoom}",
		)
	if map_style == "sat_pure":
		return (
			f"https://server.arcgisonline.com/ArcGIS/rest/services/World_Imagery/MapServer/tile/{zoom}/{ty}/{tx}",
			None,
			f"sat_{zoom}",
			None,
		)
	if map_style == "topo_map":
		return (
			f"https://server.arcgisonline.com/ArcGIS/rest/services/World_Topo_Map/MapServer/tile/{zoom}/{ty}/{tx}",
			None,
			f"topo_{zoom}",
			None,
		)
	return (
		f"https://tile.openstreetmap.org/{zoom}/{tx}/{ty}.png",
		None,
		f"osm_{zoom}",
		None,
	)


def prepare_tiles_and_masters(cameras, bounds, overview_zoom, fin_start, cache_dir: pathlib.Path, map_style: str):
	cache_dir.mkdir(parents=True, exist_ok=True)
	sty_11 = cache_dir / f"styled_11_{map_style}"
	sty_11.mkdir(parents=True, exist_ok=True)

	# Cap z=11 tiles to valid world coords & skip huge cross-continent spreads (falls back smoothly to overview_zoom!)
	needed_z11 = set()
	max_t11 = (2**11) - 1
	for f in range(0, min(len(cameras), fin_start)):
		clat, clng, span = cameras[f]
		if span > 1.15:
			continue
		cx, cy = latlng_to_world_px(clat, clng, 11)
		lx, _ = latlng_to_world_px(clat, clng - span / 2.0, 11)
		rx, _ = latlng_to_world_px(clat, clng + span / 2.0, 11)
		sw = rx - lx
		sh = sw * (HEIGHT / WIDTH)
		for tx in range(max(0, int((cx - sw / 2.0) // 256)), min(max_t11, int((cx + sw / 2.0) // 256)) + 1):
			for ty in range(max(0, int((cy - sh / 2.0) // 256)), min(max_t11, int((cy + sh / 2.0) // 256)) + 1):
				needed_z11.add((tx, ty))

	z11_tiles = None
	if needed_z11:
		dl_jobs = []
		for tx, ty in needed_z11:
			u1, u2, d1, d2 = _tile_urls_for_style(map_style, 11, tx, ty)
			(cache_dir / d1).mkdir(parents=True, exist_ok=True)
			p1 = cache_dir / d1 / f"{tx}_{ty}.img"
			if not p1.exists():
				dl_jobs.append((u1, p1, {"User-Agent": "TimelineReelStudio/1.1"}))
			if u2 and d2:
				(cache_dir / d2).mkdir(parents=True, exist_ok=True)
				p2 = cache_dir / d2 / f"{tx}_{ty}.img"
				if not p2.exists():
					dl_jobs.append((u2, p2, {"User-Agent": "TimelineReelStudio/1.1"}))
		if dl_jobs:
			print(f"Downloading {len(dl_jobs)} z=11 tiles...")
			with ThreadPoolExecutor(max_workers=12) as ex:
				list(ex.map(_download_file, dl_jobs))

		z11_tiles = {}
		for tx, ty in needed_z11:
			cp = sty_11 / f"{tx}_{ty}.png"
			if cp.exists():
				z11_tiles[(tx, ty)] = Image.open(cp).convert("RGB")
			else:
				_, u2, d1, d2 = _tile_urls_for_style(map_style, 11, tx, ty)
				i1 = Image.open(cache_dir / d1 / f"{tx}_{ty}.img").convert("RGB")
				i2 = Image.open(cache_dir / d2 / f"{tx}_{ty}.img").convert("RGB") if u2 and d2 else i1
				tile = style_map_tile(i1, i2, map_style)
				tile.save(cp)
				z11_tiles[(tx, ty)] = tile

	min_la, max_la, min_ln, max_ln = bounds
	x0, y1 = latlng_to_world_px(min_la, min_ln, overview_zoom)
	x1, y0 = latlng_to_world_px(max_la, max_ln, overview_zoom)
	max_t_ov = (2**overview_zoom) - 1
	tx0 = max(0, int(x0 // 256))
	ty0 = max(0, int(y0 // 256))
	tx1 = min(max_t_ov, int(x1 // 256))
	ty1 = min(max_t_ov, int(y1 // 256))
	master_cache_p = cache_dir / f"master_z{overview_zoom}_{map_style}_{tx0}_{ty0}_{tx1}_{ty1}.png"
	if master_cache_p.exists():
		master_ov = Image.open(master_cache_p).convert("RGB")
	else:
		dl_ov = []
		for tx in range(tx0, tx1 + 1):
			for ty in range(ty0, ty1 + 1):
				u1, u2, d1, d2 = _tile_urls_for_style(map_style, overview_zoom, tx, ty)
				(cache_dir / d1).mkdir(parents=True, exist_ok=True)
				p1 = cache_dir / d1 / f"{tx}_{ty}.img"
				if not p1.exists():
					dl_ov.append((u1, p1, {"User-Agent": "TimelineReelStudio/1.1"}))
				if u2 and d2:
					(cache_dir / d2).mkdir(parents=True, exist_ok=True)
					p2 = cache_dir / d2 / f"{tx}_{ty}.img"
					if not p2.exists():
						dl_ov.append((u2, p2, {"User-Agent": "TimelineReelStudio/1.1"}))
		if dl_ov:
			print(f"Downloading {len(dl_ov)} z={overview_zoom} tiles...")
			with ThreadPoolExecutor(max_workers=12) as ex:
				list(ex.map(_download_file, dl_ov))
		cols, rows = tx1 - tx0 + 1, ty1 - ty0 + 1
		master_ov = Image.new("RGB", (cols * 256, rows * 256), (18, 22, 30))
		for tx in range(tx0, tx1 + 1):
			for ty in range(ty0, ty1 + 1):
				_, u2, d1, d2 = _tile_urls_for_style(map_style, overview_zoom, tx, ty)
				i1 = Image.open(cache_dir / d1 / f"{tx}_{ty}.img").convert("RGB")
				i2 = Image.open(cache_dir / d2 / f"{tx}_{ty}.img").convert("RGB") if u2 and d2 else i1
				master_ov.paste(style_map_tile(i1, i2, map_style), ((tx - tx0) * 256, (ty - ty0) * 256))
		master_ov.save(master_cache_p)

	return z11_tiles, master_ov, tx0 * 256, ty0 * 256, overview_zoom


def render_map_crop_tiles_z11(z11_tiles, clat, clng, lng_span):
	cx_w, cy_w = latlng_to_world_px(clat, clng, 11)
	lx_w, _ = latlng_to_world_px(clat, clng - lng_span / 2.0, 11)
	rx_w, _ = latlng_to_world_px(clat, clng + lng_span / 2.0, 11)
	span_w = rx_w - lx_w
	scale = WIDTH / span_w
	half_h_w = (HEIGHT / 2.0) / scale

	wx0, wy0 = cx_w - span_w / 2.0, cy_w - half_h_w
	wx1, wy1 = cx_w + span_w / 2.0, cy_w + half_h_w
	tx0, ty0 = int(wx0 // 256), int(wy0 // 256)
	tx1, ty1 = int(wx1 // 256), int(wy1 // 256)

	patch = Image.new("RGB", ((tx1 - tx0 + 1) * 256, (ty1 - ty0 + 1) * 256), (18, 22, 30))
	for tx in range(tx0, tx1 + 1):
		for ty in range(ty0, ty1 + 1):
			t = z11_tiles.get((tx, ty))
			if t is not None:
				patch.paste(t, ((tx - tx0) * 256, (ty - ty0) * 256))

	frame = patch.crop((wx0 - tx0 * 256, wy0 - ty0 * 256, wx1 - tx0 * 256, wy1 - ty0 * 256)).resize((WIDTH, HEIGHT), Image.Resampling.BILINEAR)

	def proj(lat, lng):
		wx, wy = latlng_to_world_px(lat, lng, 11)
		return (wx - wx0) * scale, (wy - wy0) * scale

	return frame, proj


def render_map_crop(master, ox, oy, zoom, clat, clng, lng_span):
	cx_w, cy_w = latlng_to_world_px(clat, clng, zoom)
	lx_w, _ = latlng_to_world_px(clat, clng - lng_span / 2.0, zoom)
	rx_w, _ = latlng_to_world_px(clat, clng + lng_span / 2.0, zoom)
	span_w = rx_w - lx_w
	scale = WIDTH / span_w
	half_h_w = (HEIGHT / 2.0) / scale

	wx0, wy0 = cx_w - span_w / 2.0, cy_w - half_h_w
	wx1, wy1 = cx_w + span_w / 2.0, cy_w + half_h_w
	frame = master.crop((wx0 - ox, wy0 - oy, wx1 - ox, wy1 - oy)).resize((WIDTH, HEIGHT), Image.Resampling.BILINEAR)

	def proj(lat, lng):
		wx, wy = latlng_to_world_px(lat, lng, zoom)
		return (wx - wx0) * scale, (wy - wy0) * scale

	return frame, proj


def build_avatar_marker(avatar_path, size=92):
	if not avatar_path or not os.path.exists(avatar_path):
		return None
	src = Image.open(avatar_path).convert("RGBA")
	w, h = src.size
	side = min(w, h)
	left = (w - side) // 2
	top = max(0, int((h - side) * 0.2))
	crop = src.crop((left, top, left + side, top + side)).resize((size - 12, size - 12), Image.Resampling.LANCZOS)

	mask = Image.new("L", (size - 12, size - 12), 0)
	ImageDraw.Draw(mask).ellipse([0, 0, size - 13, size - 13], fill=255)

	canvas = Image.new("RGBA", (size + 16, size + 16), (0, 0, 0, 0))
	shadow = Image.new("RGBA", (size + 16, size + 16), (0, 0, 0, 0))
	ImageDraw.Draw(shadow).ellipse([8, 10, size + 8, size + 10], fill=(0, 0, 0, 185))
	shadow = shadow.filter(ImageFilter.GaussianBlur(radius=5))
	canvas = Image.alpha_composite(canvas, shadow)

	ImageDraw.Draw(canvas).ellipse([8, 8, size + 8, size + 8], fill=(255, 255, 255, 255))
	canvas.paste(crop, (14, 14), mask)
	return canvas


def build_scrims():
	top_scrim = Image.new("RGBA", (WIDTH, 420), (0, 0, 0, 0))
	tdraw = ImageDraw.Draw(top_scrim)
	for i in range(420):
		a = int(200 * ((1.0 - i / 420.0) ** 1.45))
		tdraw.line([(0, i), (WIDTH, i)], fill=(6, 10, 18, a))

	bot_scrim = Image.new("RGBA", (WIDTH, 420), (0, 0, 0, 0))
	bdraw = ImageDraw.Draw(bot_scrim)
	for i in range(420):
		a = int(190 * ((1.0 - i / 420.0) ** 1.5))
		bdraw.line([(0, 419 - i), (WIDTH, 419 - i)], fill=(6, 10, 18, a))

	fin_grad = Image.new("RGBA", (WIDTH, 920), (0, 0, 0, 0))
	fdraw = ImageDraw.Draw(fin_grad)
	for row in range(920):
		a = int(205 * ((1.0 - row / 920.0) ** 1.35))
		fdraw.line([(0, row), (WIDTH, row)], fill=(8, 12, 22, a))

	return top_scrim, bot_scrim, fin_grad


def draw_text_shadow(draw, pos, text, font, fill, shadow_alpha=165):
	x, y = pos
	draw.text((x + 2, y + 3), text, font=font, fill=(0, 0, 0, shadow_alpha))
	draw.text((x, y), text, font=font, fill=fill)


def _rects_overlap(a, b, pad=8):
	return not (a[2] + pad < b[0] or a[0] - pad > b[2] or a[3] + pad < b[1] or a[1] - pad > b[3])


def place_smart_pill_labels(odraw, candidates, font, top_m, bot_m, reserved_rects=None):
	"""Try 4 directions around each pin (right, left, above, below) and place cleanly without overlapping existing pills or avatar."""
	placed = list(reserved_rects or [])
	for text, sx, sy, col in candidates:
		if not (35 <= sx <= WIDTH - 70 and top_m <= sy <= HEIGHT - bot_m):
			continue
		bbox = odraw.textbbox((0, 0), text, font=font)
		tw, th = bbox[2] - bbox[0], bbox[3] - bbox[1]
		pad_x, pad_y = 14, 8
		bw, bh = tw + pad_x * 2, th + pad_y * 2

		# Candidate anchor rects: Right, Left, Above, Below
		tries = [
			(sx + 16, sy - bh // 2),
			(sx - bw - 16, sy - bh // 2),
			(sx - bw // 2, sy - bh - 16),
			(sx - bw // 2, sy + 16),
		]
		chosen = None
		for rx0, ry0 in tries:
			rx1, ry1 = rx0 + bw, ry0 + bh
			if rx0 < 20 or rx1 > WIDTH - 75 or ry0 < top_m or ry1 > HEIGHT - bot_m:
				continue
			rect = [rx0, ry0, rx1, ry1]
			if not any(_rects_overlap(rect, p) for p in placed):
				chosen = rect
				break

		if chosen is not None:
			odraw.ellipse([sx - 7, sy - 7, sx + 7, sy + 7], fill=col + (255,), outline=(255, 255, 255, 255), width=2)
			odraw.rounded_rectangle(chosen, radius=14, fill=(10, 15, 28, 228), outline=col + (240,), width=2)
			odraw.text((chosen[0] + pad_x, chosen[1] + pad_y - 2), text, font=font, fill=(248, 250, 252, 255))
			placed.append(chosen)


def decimate_screen_pts(pts, min_step=2.5):
	if len(pts) <= 2:
		return pts
	out = [pts[0]]
	lx, ly = pts[0]
	for x, y in pts[1:-1]:
		if abs(x - lx) >= min_step or abs(y - ly) >= min_step:
			out.append((x, y))
			lx, ly = x, y
	out.append(pts[-1])
	return out


def render_frame(f):
	trips = _G["trips"]
	landmarks = _G["landmarks"]
	schedules = _G["schedules"]
	stats = _G["stats"]
	cameras = _G["cameras"]
	fin_start = _G["fin_start"]
	fin_end = _G["fin_end"]
	title_txt = _G["title"]
	subtitle_txt = _G["subtitle"]
	min_trip_km = _G["min_trip_km"]
	z11_tiles = _G["z11_tiles"]
	master_ov, ox_ov, oy_ov, ov_zoom = _G["master_ov"], _G["ox_ov"], _G["oy_ov"], _G["ov_zoom"]
	avatar = _G["avatar"]
	fonts = _G["fonts"]
	top_scrim, bot_scrim, finale_grad = _G["top_scrim"], _G["bot_scrim"], _G["finale_grad"]

	clat, clng, span = cameras[f]
	if z11_tiles is not None and span <= 1.15 and f < fin_start:
		frame, proj = render_map_crop_tiles_z11(z11_tiles, clat, clng, span)
	else:
		frame, proj = render_map_crop(master_ov, ox_ov, oy_ov, ov_zoom, clat, clng, span)

	frame.paste(top_scrim, (0, 0), top_scrim)
	if f < fin_start:
		frame.paste(bot_scrim, (0, HEIGHT - 420), bot_scrim)
	odraw = ImageDraw.Draw(frame, "RGBA")

	total_km_so_far = 0.0
	active_dot = None
	active_trip = trips[0]
	active_date = format_date_human(trips[0]["times"][0])
	completed_count = 0

	for idx, tr in enumerate(trips):
		sf, ef = schedules[idx]
		if f < sf:
			continue
		prog = 1.0 if f >= ef else (f - sf) / max(1, (ef - sf))
		vis_pts, dot, km_done, cur_ts = interpolate_trip(tr, prog)
		total_km_so_far += km_done
		if sf <= f <= ef or f > ef:
			active_dot = dot
			active_trip = tr
			active_date = format_date_human(cur_ts)
		completed_count = idx + 1

		screen_pts = decimate_screen_pts([proj(la, ln) for la, ln in vis_pts])
		if len(screen_pts) >= 2:
			col, core = tr["color"], tr["core"]
			if f >= fin_start or (sf <= f <= ef):
				odraw.line(screen_pts, fill=col + (70,), width=20, joint="curve")
				odraw.line(screen_pts, fill=col + (245,), width=9, joint="curve")
				odraw.line(screen_pts, fill=core + (180,), width=3, joint="curve")
			else:
				odraw.line(screen_pts, fill=col + (140,), width=6, joint="curve")

	reserved = []
	if active_dot is not None and f < fin_start + 25:
		adx, ady = proj(active_dot[0], active_dot[1])
		reserved.append([adx - 56, ady - 56, adx + 56, ady + 56])

	# Project discovered landmarks cleanly with 2D collision avoidance (shows Vadnagar, Satlasana, Bhiloda, Vadodara, Mumbai, etc. without overlap!)
	visible_lm = []
	for name, la, ln, col, min_id, score in landmarks:
		if completed_count < min_id:
			continue
		sx, sy = proj(la, ln)
		visible_lm.append((name, sx, sy, col))
	if f >= fin_start:
		place_smart_pill_labels(odraw, visible_lm, fonts["label"], top_m=495, bot_m=75, reserved_rects=reserved)
	else:
		place_smart_pill_labels(odraw, visible_lm, fonts["label"], top_m=345, bot_m=340, reserved_rects=reserved)

	if active_dot is not None and f < fin_start + 25:
		dx, dy = proj(active_dot[0], active_dot[1])
		pulse_r = 54 + 7 * math.sin(f * 0.28)
		odraw.ellipse([dx - pulse_r, dy - pulse_r, dx + pulse_r, dy + pulse_r], fill=active_trip["color"] + (85,))
		odraw.ellipse([dx - pulse_r, dy - pulse_r, dx + pulse_r, dy + pulse_r], outline=active_trip["color"] + (210,), width=2)
		if avatar is not None:
			aw, ah = avatar.size
			frame.paste(avatar, (int(dx - aw // 2), int(dy - ah // 2)), avatar)
		else:
			odraw.ellipse([dx - 16, dy - 16, dx + 16, dy + 16], fill=(255, 255, 255, 255), outline=active_trip["color"] + (255,), width=4)

	if f < fin_start or (f < fin_end and ease_in_out((f - fin_start) / max(1, (fin_end - fin_start))) < 0.45):
		fdraw = ImageDraw.Draw(frame, "RGBA")
		km_big = f"{int(round(total_km_so_far)):,} km"
		kb = fdraw.textbbox((0, 0), km_big, font=fonts["hud_km"])
		kw, kh = kb[2] - kb[0], kb[3] - kb[1]
		draw_text_shadow(fdraw, ((WIDTH - kw) // 2, 102), km_big, fonts["hud_km"], (255, 255, 255, 255))

		trip_sub = f"TRIP {active_trip['id']:02d} / {len(trips):02d}   •   {active_date}"
		sb = fdraw.textbbox((0, 0), trip_sub, font=fonts["hud_sub"])
		sw, sh = sb[2] - sb[0], sb[3] - sb[1]
		sx_sub = (WIDTH - sw) // 2 + 12
		sy_sub = 102 + kh + 24
		fdraw.ellipse([sx_sub - 24, sy_sub + 5, sx_sub - 10, sy_sub + 19], fill=active_trip["color"] + (255,))
		draw_text_shadow(fdraw, (sx_sub, sy_sub), trip_sub, fonts["hud_sub"], (226, 232, 240, 245))

		tb = fdraw.textbbox((0, 0), title_txt, font=fonts["hud_title"])
		tw, th = tb[2] - tb[0], tb[3] - tb[1]
		y_title = sy_sub + sh + 16
		draw_text_shadow(fdraw, ((WIDTH - tw) // 2, y_title), title_txt, fonts["hud_title"], (248, 250, 252, 255))

		if subtitle_txt:
			sub_b = fdraw.textbbox((0, 0), subtitle_txt, font=fonts["bot_sub"])
			sub_w = sub_b[2] - sub_b[0]
			draw_text_shadow(fdraw, ((WIDTH - sub_w) // 2, y_title + th + 12), subtitle_txt, fonts["bot_sub"], (203, 213, 225, 235))

		dest_txt = active_trip["dest"]
		db = fdraw.textbbox((0, 0), dest_txt, font=fonts["bot_dest"])
		dw, dh = db[2] - db[0], db[3] - db[1]
		dx_txt = (WIDTH - dw) // 2 + 18
		ay = 1580 + dh // 2 + 4
		ax0 = dx_txt - 46
		fdraw.line([(ax0, ay), (ax0 + 26, ay)], fill=active_trip["color"] + (255,), width=4)
		fdraw.line([(ax0 + 16, ay - 9), (ax0 + 26, ay), (ax0 + 16, ay + 9)], fill=active_trip["color"] + (255,), width=4)
		draw_text_shadow(fdraw, (dx_txt, 1580), dest_txt, fonts["bot_dest"], (255, 255, 255, 255))

		bot_sub = f"{round(active_trip['total_km']):,} km  •  {active_trip['month_lbl']}"
		bsb = fdraw.textbbox((0, 0), bot_sub, font=fonts["bot_sub"])
		bsw = bsb[2] - bsb[0]
		draw_text_shadow(fdraw, ((WIDTH - bsw) // 2, 1580 + dh + 18), bot_sub, fonts["bot_sub"], (203, 213, 225, 240))
	else:
		af = 1.0 if f >= fin_end else (ease_in_out((f - fin_start) / max(1, (fin_end - fin_start))) - 0.45) / 0.55
		if af >= 0.99:
			g = finale_grad
		else:
			g = finale_grad.copy()
			_, _, _, a_ch = g.split()
			g.putalpha(a_ch.point(lambda p: int(p * af)))
		frame.paste(g, (0, 0), g)

		a = int(255 * af)
		ov = Image.new("RGBA", (WIDTH, 560), (0, 0, 0, 0))
		fdraw = ImageDraw.Draw(ov)
		tb = fdraw.textbbox((0, 0), title_txt, font=fonts["fin_title"])
		fdraw.text(((WIDTH - (tb[2] - tb[0])) // 2, 88), title_txt, font=fonts["fin_title"], fill=(255, 255, 255, a))

		lbl = f"TOTAL DISTANCE (>{int(min_trip_km)} KM)"
		lb = fdraw.textbbox((0, 0), lbl, font=fonts["fin_lbl"])
		fdraw.text(((WIDTH - (lb[2] - lb[0])) // 2, 168), lbl, font=fonts["fin_lbl"], fill=(203, 213, 225, a))

		km_txt = f"{int(round(stats['total_km'])):,} km"
		kb = fdraw.textbbox((0, 0), km_txt, font=fonts["fin_big"])
		fdraw.text(((WIDTH - (kb[2] - kb[0])) // 2, 204), km_txt, font=fonts["fin_big"], fill=(255, 255, 255, a))

		for clabel, cval, cx in [
			("HOURS ON ROAD", str(stats["hours_on_road"]), 220),
			("DAYS", str(stats["days"]), 540),
			(f"TRIPS (>{int(min_trip_km)} KM)", str(stats["trips_count"]), 860),
		]:
			cb = fdraw.textbbox((0, 0), clabel, font=fonts["fin_col_lbl"])
			vb = fdraw.textbbox((0, 0), cval, font=fonts["fin_col_val"])
			fdraw.text((cx - (cb[2] - cb[0]) // 2, 360), clabel, font=fonts["fin_col_lbl"], fill=(203, 213, 225, a))
			fdraw.text((cx - (vb[2] - vb[0]) // 2, 396), cval, font=fonts["fin_col_val"], fill=(255, 255, 255, a))
		frame.paste(ov, (0, 0), ov)

	return frame


def _worker_render_bytes(fno):
	return render_frame(fno).tobytes()


def main():
	t0 = time.time()
	parser = argparse.ArgumentParser()
	parser.add_argument("--mode", choices=["analyze", "previews", "video"], required=True)
	parser.add_argument("--timeline", required=True)
	parser.add_argument("--avatar", default="")
	parser.add_argument("--year", type=int, default=2026)
	parser.add_argument("--min-trip-km", type=float, default=5.0)
	parser.add_argument("--home-radius-km", type=float, default=5.0)
	parser.add_argument("--home-lat", type=float, default=None)
	parser.add_argument("--home-lng", type=float, default=None)
	parser.add_argument("--map-style", choices=list(MAP_STYLES), default="sat_osm")
	parser.add_argument("--title", default="")
	parser.add_argument("--subtitle", default="")
	parser.add_argument("--duration", type=int, default=48)
	parser.add_argument("--fps", type=int, default=30)
	parser.add_argument("--music", default="")
	parser.add_argument("--cache-dir", default="./tile_cache")
	parser.add_argument("--preview-dir", default="./previews")
	parser.add_argument("--out", default="./output.mp4")
	parser.add_argument("--workers", type=int, default=max(1, min(16, (os.cpu_count() or 4))))
	args = parser.parse_args()

	title_txt = args.title or f"My Travel Timeline {args.year}"
	cache_dir = pathlib.Path(args.cache_dir)
	trips, landmarks, stats = load_timeline_trips(
		args.timeline, args.year, args.home_radius_km, args.min_trip_km, cache_dir, args.home_lat, args.home_lng
	)

	total_frames = args.duration * args.fps
	fin_start = int(round(total_frames * 0.91))
	fin_end = int(round(total_frames * 0.95))
	schedules = build_schedule(trips, fin_start)

	if args.mode == "analyze":
		print(json.dumps({
			"stats": stats,
			"landmarks": [l[0] for l in landmarks],
			"trips": [{k: v for k, v in t.items() if k not in ("points", "times", "cum_km")} for t in trips],
		}))
		return

	bounds, cam_full, overview_zoom = compute_geo_bounds(trips)
	cameras = precompute_cameras(trips, schedules, total_frames, fin_start, fin_end, bounds, cam_full)
	print("STAGE Downloading & blending map tiles...", flush=True)
	z11_tiles, master_ov, ox_ov, oy_ov, ov_zoom = prepare_tiles_and_masters(
		cameras, bounds, overview_zoom, fin_start, cache_dir, args.map_style
	)
	avatar = build_avatar_marker(args.avatar, size=92)
	top_scrim, bot_scrim, finale_grad = build_scrims()

	_G.update({
		"trips": trips,
		"landmarks": landmarks,
		"schedules": schedules,
		"stats": stats,
		"cameras": cameras,
		"fin_start": fin_start,
		"fin_end": fin_end,
		"title": title_txt,
		"subtitle": args.subtitle.strip(),
		"min_trip_km": args.min_trip_km,
		"z11_tiles": z11_tiles,
		"master_ov": master_ov,
		"ox_ov": ox_ov,
		"oy_ov": oy_ov,
		"ov_zoom": ov_zoom,
		"avatar": avatar,
		"top_scrim": top_scrim,
		"bot_scrim": bot_scrim,
		"finale_grad": finale_grad,
		"fonts": {
			"hud_km": ImageFont.truetype(FONT_BOLD, 96),
			"hud_sub": ImageFont.truetype(FONT_BOLD, 24),
			"hud_title": ImageFont.truetype(FONT_SERIF, 40),
			"bot_dest": ImageFont.truetype(FONT_BOLD, 40),
			"bot_sub": ImageFont.truetype(FONT_BOLD, 22),
			"label": ImageFont.truetype(FONT_BOLD, 24),
			"fin_title": ImageFont.truetype(FONT_SERIF, 44),
			"fin_lbl": ImageFont.truetype(FONT_BOLD, 24),
			"fin_big": ImageFont.truetype(FONT_BOLD, 108),
			"fin_col_lbl": ImageFont.truetype(FONT_BOLD, 22),
			"fin_col_val": ImageFont.truetype(FONT_BOLD, 56),
		},
	})

	if args.mode == "previews":
		prev_dir = pathlib.Path(args.preview_dir)
		prev_dir.mkdir(parents=True, exist_ok=True)
		mid_idx = len(trips) // 2
		far_idx = max(range(len(trips)), key=lambda i: trips[i]["total_km"])
		sample_frames = sorted([
			("preview_01_start.png", schedules[0][0] + 10),
			("preview_02_mid.png", (schedules[mid_idx][0] + schedules[mid_idx][1]) // 2),
			("preview_03_longest.png", (schedules[far_idx][0] + schedules[far_idx][1]) // 2),
			("preview_04_finale.png", max(fin_end, total_frames - 25)),
		], key=lambda x: x[1])
		for name, fno in sample_frames:
			out_p = prev_dir / name
			render_frame(fno).save(out_p)
		print(f"PREVIEWS_DONE {len(sample_frames)}", flush=True)
	else:
		has_music = bool(args.music and args.music.lower() != "none" and os.path.exists(args.music))
		print("STAGE Rendering & encoding video...", flush=True)
		cmd = [
			"/usr/bin/ffmpeg", "-y",
			"-f", "rawvideo", "-vcodec", "rawvideo",
			"-pix_fmt", "rgb24", "-s", f"{WIDTH}x{HEIGHT}", "-r", str(args.fps),
			"-i", "-",
		]
		if has_music:
			cmd += ["-i", args.music]
		preset = "ultrafast" if args.workers <= 1 else "veryfast"
		crf = "21" if args.workers <= 1 else "19"
		cmd += [
			"-c:v", "libx264", "-pix_fmt", "yuv420p", "-crf", crf,
			"-preset", preset, "-threads", str(args.workers),
		]
		if args.workers <= 1:
			cmd += ["-x264-params", "rc-lookahead=10"]
		if has_music:
			cmd += ["-c:a", "aac", "-b:a", "192k", "-shortest"]
		cmd += ["-movflags", "+faststart", args.out]

		proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
		if args.workers <= 1:
			for idx, fno in enumerate(range(total_frames), 1):
				proc.stdin.write(render_frame(fno).tobytes())
				if idx % 30 == 0 or idx == total_frames:
					print(f"PROGRESS_FRAME {idx} {total_frames}", flush=True)
		else:
			ctx = mp.get_context("fork")
			with ctx.Pool(processes=args.workers) as pool:
				for idx, raw_bytes in enumerate(pool.imap(_worker_render_bytes, range(total_frames), chunksize=16), 1):
					proc.stdin.write(raw_bytes)
					if idx % 30 == 0 or idx == total_frames:
						print(f"PROGRESS_FRAME {idx} {total_frames}", flush=True)
		proc.stdin.close()
		rc = proc.wait()
		if rc != 0:
			raise RuntimeError(f"ffmpeg failed with exit code {rc}")
		print(f"VIDEO_DONE {args.out} {time.time() - t0:.2f}", flush=True)


if __name__ == "__main__":
	main()

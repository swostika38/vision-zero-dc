# Author:  Swostika Khatiwada
# Email:   swostika@iastate.edu
# Date:    December 2, 2026
# Course:  CRP 5560 - GIS Programming and Automation
#
# Overview:
# Safe Routes to School in Washington, DC.
# This program downloads crash, school, and census data,
# ranks school walking zones by crash risk and need,
# and makes charts and maps of the results.

import os
import csv
import json
import zipfile
import datetime
import requests
import arcpy
import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
plt.rcParams["font.size"] = 14

# Web services (full addresses for web services)
DCGIS = "https://maps2.dcgis.dc.gov/DCGIS/rest/services/DCGIS_DATA/"
CRASH_URL = DCGIS + "Public_Safety_WebMercator/MapServer/24/query"
HIN_URL = DCGIS + "MoveDC/MapServer/17/query"

ROADS_URL = DCGIS + "Transportation_WebMercator/MapServer/163/query"


PLACE_URLS = {
    "schools": {"DCPS": DCGIS + "Education/MapServer/5/query",
                "CHARTER": DCGIS + "Education/MapServer/1/query"},
    "metro": {"METRO": DCGIS +
              "Transportation_Rail_Bus_WebMercator/MapServer/51/query"},
    }
    
WARDS_URL = (DCGIS + "Administrative_Other_Boundaries_WebMercator/"
             "MapServer/53/query")
ACS_URL = "https://api.census.gov/data/2023/acs/acs5"
TIGER_BG_URL = ("https://www2.census.gov/geo/tiger/TIGER2023/BG/"
                "tl_2023_11_bg.zip")

# Number settings
PAGE_SIZE = 1000          # the DC website gives at most 1000 records at a time
WGS84 = 4326              # code for latitude / longitude
DC_STATE_PLANE = 26985    # code for DC's map projection (meters)
ZONE_DISTANCES = {"schools": "0.25 Miles", "metro": "0.5 Miles"}

# Census variables: population, median income, households,
# owner households with no car, renter households with no car
ACS_VARS = ["B01003_001E", "B19013_001E", "B25044_001E",
            "B25044_003E", "B25044_010E"]

# Priority score weights: fatal crash = 3, major = 2, minor = 1
SEVERITY_WEIGHTS = {"FATAL": 3, "MAJOR": 2, "MINOR": 1}

# Two periods to compare for Vision Zero: before vs. after
PERIODS = {"early": (2019, 2021), "recent": (2023, 2025)}

# A crash is "on the High Injury Network" if it is within
# 30 meters (about 100 feet) of a HIN street
HIN_DISTANCE = "30 Meters"

# DDOT made the HIN from crashes up to 2021
HIN_DATA_END = 2021


class SafeRoutesAnalysis:
    """Automates the Safe Routes to School analysis for DC."""

    def __init__(self, home_dir, start_year=2019, end_year=2025,
                 zone_distances=None):
        self.home_dir = home_dir
        self.start_year = start_year
        self.end_year = end_year
        # Use the default distances unless the toolbox gives new ones
        self.zone_distances = dict(ZONE_DISTANCES)
        if zone_distances:
            self.zone_distances.update(zone_distances)
        self.download_dir = os.path.join(home_dir, "downloads")
        self.output_dir = os.path.join(home_dir, "outputs")
        self.gdb = os.path.join(home_dir, "SafeRoutesDC.gdb")
        self.sr = arcpy.SpatialReference(DC_STATE_PLANE)
        self.log = []          
        self.layers = {}       


    def message(self, text):
        """Print a message with the time and keep it in the log."""
        stamp = datetime.datetime.now().strftime("%H:%M:%S")
        line = f"[{stamp}] {text}"
        arcpy.AddMessage(line)
        self.log.append(line)
        
    def fc(self, name):
        """Return the full path of a feature class in the gdb."""
        return os.path.join(self.gdb, name)

    def count(self, dataset):
        """Return the number of rows in a dataset."""
        return int(arcpy.management.GetCount(dataset)[0])
    
    def setup_workspace(self):
        """Create folders and the geodatabase. Returns the gdb path."""
        for folder in [self.download_dir, self.output_dir]:
            if not os.path.exists(folder):
                os.makedirs(folder)

        if arcpy.Exists(self.gdb):
            self.message("Geodatabase already exists - reusing it")
        else:
            result = arcpy.management.CreateFileGDB(self.home_dir,
                                                    "SafeRoutesDC.gdb")
            self.message(f"Created {result[0]}")

        arcpy.env.workspace = self.gdb
        arcpy.env.overwriteOutput = True
        return self.gdb

    def query_rest_layer(self, url, where, out_fields, geometry=False):
        """Download every feature from a DC GIS layer, page by page.
        Returns a list of pages."""
        pages = []
        offset = 0
        more_pages = True
        while more_pages:
            params = {"where": where,
                      "outFields": out_fields,
                      "returnGeometry": str(geometry).lower(),
                      "outSR": WGS84,
                      "orderByFields": "OBJECTID",
                      "resultOffset": offset,
                      "resultRecordCount": PAGE_SIZE,
                      "f": "json"}
            response = requests.get(url, params=params, timeout=120)
            response.raise_for_status()
            data = response.json()

            if "error" in data:
                raise RuntimeError(f"Service error: {data['error']}")

            pages.append(data)
            page_size = len(data.get("features", []))

            # The website says exceededTransferLimit
            if data.get("exceededTransferLimit") and page_size > 0:
                offset += page_size
            else:
                more_pages = False

        return pages
    @staticmethod
    def features_of(pages):
        """Combine a list of pages into one list of features."""
        features = []
        for page in pages:
            features.extend(page.get("features", []))
        return features
    @staticmethod
    def classify_severity(crash):
        """Return FATAL, MAJOR or MINOR for one crash."""
        fatal = (crash.get("FATAL_PEDESTRIAN") or 0) + \
                (crash.get("FATAL_BICYCLIST") or 0)
        major = (crash.get("MAJORINJURIES_PEDESTRIAN") or 0) + \
                (crash.get("MAJORINJURIES_BICYCLIST") or 0)
        if fatal > 0:
            return "FATAL"
        elif major > 0:
            return "MAJOR"
        else:
            return "MINOR"
    @staticmethod
    def classify_mode(crash):
        """Return PEDESTRIAN, BICYCLE or BOTH for one crash."""
        peds = crash.get("TOTAL_PEDESTRIANS") or 0
        bikes = crash.get("TOTAL_BICYCLES") or 0
        if peds > 0 and bikes > 0:
            return "BOTH"
        elif peds > 0:
            return "PEDESTRIAN"
        else:
            return "BICYCLE"

    def download_crashes(self):
        """Download pedestrian and bicycle crashes and write a CSV.
        Returns the CSV path."""
        fields = ["CRIMEID", "REPORTDATE", "WARD", "LATITUDE", "LONGITUDE",
                  "TOTAL_PEDESTRIANS", "TOTAL_BICYCLES",
                  "FATAL_PEDESTRIAN", "MAJORINJURIES_PEDESTRIAN",
                  "FATAL_BICYCLIST", "MAJORINJURIES_BICYCLIST"]


        
        where = ("(TOTAL_PEDESTRIANS > 0 OR TOTAL_BICYCLES > 0) "
                 f"AND REPORTDATE >= DATE '{self.start_year}-01-01' "
                 f"AND REPORTDATE < DATE '{self.end_year + 1}-01-01'")
        self.message(f"Downloading crashes {self.start_year}-{self.end_year}")
        features = self.features_of(
            self.query_rest_layer(CRASH_URL, where, ",".join(fields)))

        csv_path = os.path.join(self.download_dir, "ped_bike_crashes.csv")
        skipped = 0
        with open(csv_path, "w", newline="", encoding="utf-8") as out_file:
            writer = csv.writer(out_file)
            writer.writerow(["CRASHID", "CRASH_DATE", "YEAR", "WARD",
                             "LAT", "LON", "MODE", "SEVERITY",
                             "SEV_WEIGHT", "IS_SEVERE"])
            for feature in features:
                crash = feature["attributes"]
                lat = crash.get("LATITUDE")
                lon = crash.get("LONGITUDE")

                # Skip crashes with no location
                if not lat or not lon:
                    skipped += 1
                    continue
                # REPORTDATE comes
                date = datetime.datetime.fromtimestamp(
                    crash["REPORTDATE"] / 1000, datetime.timezone.utc)
                severity = self.classify_severity(crash)
                is_severe = 1 if severity in ["FATAL", "MAJOR"] else 0
                writer.writerow([crash.get("CRIMEID"),
                                 date.strftime("%Y-%m-%d"), date.year,
                                 crash.get("WARD"), lat, lon,
                                 self.classify_mode(crash), severity,
                                 SEVERITY_WEIGHTS[severity], is_severe])              


        self.message(f"  {len(features)} crashes downloaded, "
                     f"{skipped} skipped (no location)")
        return csv_path


    # Download schools and Metro stations
    def download_places(self, place_group):
        """Download one group of places (schools or metro) into a CSV.
        Returns the CSV path."""
        csv_path = os.path.join(self.download_dir, f"{place_group}.csv")
        with open(csv_path, "w", newline="", encoding="utf-8") as out_file:
            writer = csv.writer(out_file)
            writer.writerow(["PLACE_TYPE", "NAME", "LAT", "LON"])
            for place_type, url in PLACE_URLS[place_group].items():
                features = self.features_of(
                    self.query_rest_layer(url, "1=1", "*", geometry=True))
                for feature in features:
                    attrs = feature["attributes"]
                    geom = feature.get("geometry") or {}
                    # Layers name their name field differently
                    name = attrs.get("NAME") or attrs.get("SCHOOL_NAM") \
                        or "UNKNOWN"
                    writer.writerow([place_type, name.strip().upper(),
                                     geom.get("y"), geom.get("x")])
                self.message(f"  {place_type}: {len(features)} places")

        return csv_path               

    #  Download streets and boundaries (lines and polygons
    def download_rest_features(self, url, out_name, label):
        """Download a line or polygon layer and save it in the gdb.
        Returns the feature class path."""
        pages = self.query_rest_layer(url, "1=1", "*", geometry=True)
        page_fcs = []
        for number, page in enumerate(pages):
            json_path = os.path.join(self.download_dir,
                                     f"{out_name}_{number}.json")
            with open(json_path, "w") as out_file:
                json.dump(page, out_file)
            page_fc = self.fc(f"{out_name}_page_{number}")
            result = arcpy.conversion.JSONToFeatures(json_path, page_fc)
            page_fcs.append(page_fc)
        merged = self.fc(f"{out_name}_wgs84")
        result = arcpy.management.Merge(page_fcs, merged)
        out_fc = self.fc(out_name)
        result = arcpy.management.Project(merged, out_fc, self.sr)
        for temp in page_fcs + [merged]:
            result = arcpy.management.Delete(temp)

        self.message(f"  {label}: {self.count(out_fc)} features")
        return out_fc          

    # Find the ward name column
    def ward_name_field(self):
        """Find the text field that holds the ward name.
        Returns the field name."""
        text_fields = [field.name for field in
                       arcpy.ListFields(self.layers["wards"])
                       if field.type == "String"]
        for candidate in ["NAME", "LABEL", "WARD_NAME", "WARD"]:
            if candidate in text_fields:
                return candidate
        return text_fields[0]
    # ----- Download Census block groups -----
    def download_block_groups(self):
        """Download and unzip DC block group boundaries.
        Returns the shapefile path."""
        zip_path = os.path.join(self.download_dir, "tl_2023_11_bg.zip")
        response = requests.get(TIGER_BG_URL, timeout=120)
        response.raise_for_status()
        with open(zip_path, "wb") as zip_file:
            zip_file.write(response.content)

        with zipfile.ZipFile(zip_path) as archive:
            archive.extractall(self.download_dir)

        self.message("  Block group boundaries downloaded")
        return os.path.join(self.download_dir, "tl_2023_11_bg.shp")
    
    #Download Census (ACS) data 
    def download_acs(self):
        """Download ACS data for all DC block groups.
        Returns a dictionary {GEOID: {field: value}}."""
        # The Census API wants spaces written as %20
        query = ("?get=NAME," + ",".join(ACS_VARS) +
                 "&for=block%20group:*"
                 "&in=state:11&in=county:001&in=tract:*")

        
        # The free Census key is kept in a text file, not in the code
        key_path = os.path.join(self.home_dir, "census_key.txt")
        if os.path.exists(key_path):
            with open(key_path) as key_file:
                query += "&key=" + key_file.read().strip()
        else:
            saved = os.path.join(self.home_dir, "acs_dc_blockgroups.json")
            self.message("No census_key.txt - using saved ACS data")
            with open(saved) as saved_file:
                return json.load(saved_file)
            
        response = requests.get(ACS_URL + query, timeout=120)
        response.raise_for_status()
        try:
            table = response.json()
        except ValueError:
            # Show what the Census sent instead of data
            raise RuntimeError("Census API did not return data: "
                               + response.text[:300])

        header = table[0]
        acs = {}
        for row in table[1:]:
            record = dict(zip(header, row))
            geoid = (record["state"] + record["county"] +
                     record["tract"] + record["block group"])
            income = int(record["B19013_001E"])
            # The Census uses large negative codes for "no data"
            if income < 0:
                income = None
            acs[geoid] = {"POP": int(record["B01003_001E"]),
                          "MED_INC": income,
                          "HH": int(record["B25044_001E"]),
                          "NO_VEH": int(record["B25044_003E"]) +
                          int(record["B25044_010E"])}
        json_path = os.path.join(self.download_dir, "acs_dc_blockgroups.json")
        with open(json_path, "w") as out_file:
            json.dump(acs, out_file, indent=1)

        self.message(f"  ACS data for {len(acs)} block groups downloaded")
        return acs

    # ----- Turn CSV files into map points -----
    def csv_to_points(self, csv_path, out_name):
        """Turn a CSV with LAT/LON into projected points.
        Returns the output feature class path."""
        temp_fc = self.fc(out_name + "_wgs84")
        out_fc = self.fc(out_name)
        result = arcpy.management.XYTableToPoint(
            csv_path, temp_fc, "LON", "LAT",
            coordinate_system=arcpy.SpatialReference(WGS84))
        result = arcpy.management.Project(temp_fc, out_fc, self.sr)
        result = arcpy.management.Delete(temp_fc)
        self.message(f"  {out_name}: {self.count(out_fc)} points")
        return out_fc

    #  Add Census numbers to block groups
    def build_block_groups(self, shapefile, acs):
        """Project block groups, add ACS fields with an UpdateCursor,
        and dissolve a DC boundary. Returns (block_groups, boundary)."""
        bg_fc = self.fc("block_groups")
        result = arcpy.management.Project(shapefile, bg_fc, self.sr)

        new_fields = [["POP", "LONG"], ["MED_INC", "DOUBLE"],
                      ["HH", "LONG"], ["NO_VEH", "LONG"],
                      ["PCT_NO_VEH", "DOUBLE"]]
        result = arcpy.management.AddFields(bg_fc, new_fields)
        
        matched = 0
        cursor_fields = ["GEOID", "POP", "MED_INC", "HH", "NO_VEH",
                         "PCT_NO_VEH"]
        with arcpy.da.UpdateCursor(bg_fc, cursor_fields) as cursor:
            for row in cursor:
                data = acs.get(row[0])
                if data is None:
                    continue
                row[1] = data["POP"]
                row[2] = data["MED_INC"]
                row[3] = data["HH"]
                row[4] = data["NO_VEH"]
                if data["HH"] > 0:
                    row[5] = round(100 * data["NO_VEH"] / data["HH"], 1)
                else:
                    row[5] = None
                cursor.updateRow(row)
                matched += 1
        self.message(f"  ACS joined to {matched} block groups")

        boundary = self.fc("dc_boundary")
        result = arcpy.management.Dissolve(bg_fc, boundary)
        return bg_fc, boundary               

    # ----- Keep only features inside DC -----
    def clip_to_dc(self, in_fc, out_name):
        """Clip a layer to the DC boundary. Returns the output path."""
        out_fc = self.fc(out_name)
        result = arcpy.analysis.Clip(in_fc, self.layers["boundary"], out_fc)
        removed = self.count(in_fc) - self.count(out_fc)
        self.message(f"  {out_name}: clip removed {removed} outside DC")
        result = arcpy.management.Delete(in_fc)
        return out_fc

    # STEP 1: run all data preparation
    def prepare_data(self):
        """STEP 1: download and prepare all data.
        Returns the dictionary of layers."""
        self.setup_workspace()
    def prepare_data(self):
        """STEP 1: download and prepare all data.
        Returns the dictionary of layers."""
        self.setup_workspace()
        if not arcpy.Exists(self.fc("roads")):                        
            self.download_rest_features(ROADS_URL, "roads", "Roads")  
        needed = ["crashes", "schools", "metro", "hin", "wards",
                  "block_groups", "dc_boundary"]       
        needed = ["crashes", "schools", "metro", "hin", "wards",
                  "block_groups", "dc_boundary"]
        if all(arcpy.Exists(self.fc(name)) for name in needed):
            self.message("STEP 1 outputs found - skipping downloads")
            for name in needed:
                self.layers[name] = self.fc(name)
            self.layers["boundary"] = self.fc("dc_boundary")
            return self.layers
        
        self.message("STEP 1: downloading data")
        crash_csv = self.download_crashes()
        school_csv = self.download_places("schools")
        metro_csv = self.download_places("metro")
        bg_shapefile = self.download_block_groups()
        acs = self.download_acs()

        self.message("STEP 1: building feature classes")
        bg_fc, boundary = self.build_block_groups(bg_shapefile, acs)
        self.layers["block_groups"] = bg_fc
        self.layers["boundary"] = boundary
        self.layers["crashes"] = self.clip_to_dc(
            self.csv_to_points(crash_csv, "crashes_all"), "crashes")
        self.layers["schools"] = self.clip_to_dc(
            self.csv_to_points(school_csv, "schools_all"), "schools")
        self.layers["metro"] = self.clip_to_dc(
            self.csv_to_points(metro_csv, "metro_all"), "metro")
        self.layers["hin"] = self.download_rest_features(
            HIN_URL, "hin", "High Injury Network")
        self.layers["wards"] = self.download_rest_features(
            WARDS_URL, "wards", "Wards")
        return self.layers
    
    # ===== STEP 2: Analysis =====

    # Replace old results without breaking the maps 
    def swap_in(self, new_fc, out_fc):
        """Move new_fc into out_fc without deleting out_fc, so map
        layers keep their symbology. Returns out_fc."""
        if arcpy.Exists(out_fc):
            result = arcpy.management.DeleteRows(out_fc)
            result = arcpy.management.Append(new_fc, out_fc, "NO_TEST")
            result = arcpy.management.Delete(new_fc)
        else:
            result = arcpy.management.Rename(new_fc, out_fc)
        return out_fc
    
    # Draw walking zones around each place
    def build_zones(self, place_group):
        """Buffer each place by its walking distance.
        Returns the zones feature class path."""
        places = self.layers[place_group]
        existing = [field.name for field in arcpy.ListFields(places)]
        if "PLACE_ID" not in existing:
            result = arcpy.management.AddField(places, "PLACE_ID", "LONG")
        result = arcpy.management.CalculateField(places, "PLACE_ID",
                                                 "!OBJECTID!", "PYTHON3")
        zones = self.fc(f"{place_group}_zones")
        new_zones = self.fc(f"temp_{place_group}_zones")
        distance = self.zone_distances[place_group]
        result = arcpy.analysis.Buffer(places, new_zones, distance)
        zones = self.swap_in(new_zones, zones)
        self.message(f"  {place_group}: {self.count(zones)} walking zones")
        return zones

    # Count crashes in each walking zone 
    def crashes_by_zone(self, zones):
        """Count crashes in each zone with a SearchCursor.
        Returns (stats per place, crash ids near any place)."""
        joined = self.fc("temp_crash_zone_join")
        result = arcpy.analysis.SpatialJoin(
            self.layers["crashes"], zones, joined,
            join_operation="JOIN_ONE_TO_MANY", match_option="INTERSECT")
        stats = {}
        near_ids = set()
        fields = ["PLACE_ID", "TARGET_FID", "SEV_WEIGHT", "IS_SEVERE"]
        with arcpy.da.SearchCursor(joined, fields) as cursor:
            for place_id, crash_id, weight, severe in cursor:
                if place_id is None:
                    continue
                place = stats.setdefault(place_id, {"TOTAL": 0,
                                                    "SEVERE": 0,
                                                    "WEIGHTED": 0})
                place["TOTAL"] += 1
                place["SEVERE"] += severe
                place["WEIGHTED"] += weight
                near_ids.add(crash_id)

        result = arcpy.management.Delete(joined)
        return stats, near_ids
    # ----- Find each school's neighborhood (Census) -----
    def place_context(self, place_group):
        """Find the block group each place sits in.
        Returns {PLACE_ID: (PCT_NO_VEH, MED_INC)}."""
        joined = self.fc("temp_place_bg_join")
        result = arcpy.analysis.SpatialJoin(
            self.layers[place_group], self.layers["block_groups"], joined,
            join_operation="JOIN_ONE_TO_ONE", match_option="WITHIN")
        context = {}
        with arcpy.da.SearchCursor(joined, ["PLACE_ID", "PCT_NO_VEH",
                                            "MED_INC"]) as cursor:
            for place_id, pct_no_veh, income in cursor:
                context[place_id] = (pct_no_veh, income)
        result = arcpy.management.Delete(joined)
        return context
    # ----- Find each school's ward (Geometry objects) -----
    def place_wards(self, place_group):
        """Find the ward of each place: a place is in a ward if the
        ward polygon contains its point. Returns {PLACE_ID: ward name}."""
        name_field = self.ward_name_field()
        wards = []
        with arcpy.da.SearchCursor(self.layers["wards"],
                                   ["SHAPE@", name_field]) as cursor:
            for shape, name in cursor:
                wards.append((shape, name))

        ward_of = {}
        with arcpy.da.SearchCursor(self.layers[place_group],
                                   ["PLACE_ID", "SHAPE@"]) as cursor:
            for place_id, point in cursor:
                ward_of[place_id] = "Unknown"
                for shape, name in wards:
                    if shape.contains(point):
                        ward_of[place_id] = name
                        break
        return ward_of

    # ----- Which zones touch another layer (e.g. the HIN) -----
    def places_touching(self, zones, other_fc, where=None):
        """Return the set of PLACE_IDs whose zone touches other_fc."""
        zone_layer = arcpy.management.MakeFeatureLayer(
            zones, "zone_layer")[0]
        other_layer = arcpy.management.MakeFeatureLayer(
            other_fc, "other_layer", where)[0]
        result = arcpy.management.SelectLayerByLocation(
            zone_layer, "INTERSECT", other_layer)
        touching = set()
        with arcpy.da.SearchCursor(zone_layer, ["PLACE_ID"]) as cursor:
            for row in cursor:
                touching.add(row[0])
        result = arcpy.management.Delete(zone_layer)
        result = arcpy.management.Delete(other_layer)
        return touching
    # ----- Priority score formula -----
    @staticmethod
    def priority_score(weighted, pct_no_veh):
        """Weighted crashes, raised where many households have no car.
        Returns a rounded score."""
        if pct_no_veh is None:
            pct_no_veh = 0
        return round(weighted * (1 + pct_no_veh / 100), 1)
    # ----- Rank the places -----
    def rank_places(self, place_group, zones, stats, context, on_hin,
                    ward_of=None):
        """Write results onto the zones, rank them, and export a CSV.
        Returns the list of result rows, highest priority first."""
        ward_of = ward_of or {}
        rows = []
        with arcpy.da.SearchCursor(self.layers[place_group],
                                   ["PLACE_ID", "NAME",
                                    "PLACE_TYPE"]) as cursor:
            for place_id, name, place_type in cursor:
                crash = stats.get(place_id, {"TOTAL": 0, "SEVERE": 0,
                                             "WEIGHTED": 0})
                pct_no_veh, income = context.get(place_id, (None, None))

                rows.append({"PLACE_ID": place_id, "NAME": name,
                             "TYPE": place_type,
                             "WARD": ward_of.get(place_id, "Unknown"),
                             "TOTAL": crash["TOTAL"],
                             "SEVERE": crash["SEVERE"],
                             "WEIGHTED": crash["WEIGHTED"],
                             "PCT_NO_VEH": pct_no_veh,
                             "MED_INC": income,
                             "ON_HIN": "YES" if place_id in on_hin else "NO",
                             "SCORE": self.priority_score(crash["WEIGHTED"],
                                                          pct_no_veh)})


        rows.sort(key=lambda row: row["SCORE"], reverse=True)
        
        # Same campus listed twice: names start the same and the crash
        # counts are identical. Rank only the first copy (copy gets 0).
        seen = set()
        rank = 0
        for row in rows:
            key = (row["NAME"][:25], row["TOTAL"], row["SEVERE"],
                   row["WEIGHTED"])
            if key in seen:
                row["RANK"] = 0
                self.message(f"  Duplicate skipped in ranking: {row['NAME']}")
                continue
            seen.add(key)
            rank += 1
            row["RANK"] = rank
        rows = [row for row in rows if row["RANK"] > 0] + \
               [row for row in rows if row["RANK"] == 0]
        
        # Write the results onto the zone polygons for mapping
        new_fields = [["WARD", "TEXT", "", 20],
                      ["TOTAL", "LONG"], ["SEVERE", "LONG"],
                      ["WEIGHTED", "LONG"], ["PCT_NO_VEH", "DOUBLE"],
                      ["ON_HIN", "TEXT", "", 3], ["SCORE", "DOUBLE"],
                      ["RANK", "LONG"]]
        result = arcpy.management.AddFields(zones, new_fields)
        by_id = {row["PLACE_ID"]: row for row in rows}
        cursor_fields = ["PLACE_ID"] + [field[0] for field in new_fields]
        with arcpy.da.UpdateCursor(zones, cursor_fields) as cursor:
            for zone in cursor:
                row = by_id[zone[0]]
                zone[1:] = [row[name] for name in cursor_fields[1:]]
                cursor.updateRow(zone)
        csv_path = os.path.join(self.output_dir,
                                f"{place_group}_ranking.csv")
        with open(csv_path, "w", newline="", encoding="utf-8") as out_file:
            writer = csv.DictWriter(out_file, fieldnames=list(rows[0]))
            writer.writeheader()
            writer.writerows(rows)
        self.message(f"  {place_group}: ranking saved to {csv_path}")
        return rows
    # Count severe crashes per year 
    def severe_by_year(self, crash_ids=None):
        """Count severe crashes per year, for all of DC or only for
        the given crash ids. Returns {year: count}."""
        counts = {year: 0 for year in range(self.start_year,
                                            self.end_year + 1)}
        fields = ["OBJECTID", "YEAR", "IS_SEVERE"]
        with arcpy.da.SearchCursor(self.layers["crashes"], fields) as cursor:
            for crash_id, year, severe in cursor:
                if crash_ids is not None and crash_id not in crash_ids:
                    continue
                if year in counts and severe == 1:
                    counts[year] += 1
        return counts   

    # ----- Hot spot analysis for two periods -----
    def run_hotspots(self):
        """Optimized Hot Spot Analysis for the early and recent periods,
        with the same cell size and distance so they can be compared.
        Returns {period: hot spot feature class}."""
        hotspots = {}
        for period, (first, last) in PERIODS.items():
            where = f"YEAR >= {first} AND YEAR <= {last}"
            period_layer = arcpy.management.MakeFeatureLayer(
                self.layers["crashes"], f"crashes_{period}", where)[0]
            out_fc = self.fc(f"hotspots_{period}")
            new_fc = self.fc(f"temp_hotspots_{period}")
            result = arcpy.stats.OptimizedHotSpotAnalysis(
                period_layer, new_fc,
                Incident_Data_Aggregation_Method=
                "COUNT_INCIDENTS_WITHIN_FISHNET_POLYGONS",
                Bounding_Polygons_Defining_Where_Incidents_Are_Possible=
                self.layers["boundary"],
                Cell_Size="250 Meters", Distance_Band="1000 Meters")
            hotspots[period] = self.swap_in(new_fc, out_fc)
            result = arcpy.management.Delete(period_layer)
            self.message(f"  Hot spots {first}-{last} done")
        return hotspots


    # ===== Vision Zero and equity tests =====

    # ----- Share of severe crashes on the HIN, by year -----
    def hin_share_by_year(self):
        """For each year, the share of severe crashes near a High
        Injury Network street. Returns {year: {...}} plus two periods."""
        results = {}
        hin_layer = arcpy.management.MakeFeatureLayer(
            self.layers["hin"], "hin_layer")[0]

        for year in range(self.start_year, self.end_year + 1):
            where = f"YEAR = {year} AND IS_SEVERE = 1"
            year_layer = arcpy.management.MakeFeatureLayer(
                self.layers["crashes"], "severe_year", where)[0]
            total = self.count(year_layer)
            result = arcpy.management.SelectLayerByLocation(
                year_layer, "WITHIN_A_DISTANCE", hin_layer, HIN_DISTANCE)
            fid_set = arcpy.Describe(year_layer).FIDSet
            on_hin = len(fid_set.split(";")) if fid_set else 0
            share = round(100 * on_hin / total, 1) if total > 0 else None
            results[year] = {"severe": total, "on_hin": on_hin,
                             "share_pct": share}
            result = arcpy.management.Delete(year_layer)

        result = arcpy.management.Delete(hin_layer)
        # Group the years: inside the HIN data window and after it
        periods = {"through_" + str(HIN_DATA_END): [],
                   "after_" + str(HIN_DATA_END): []}
        for year, values in results.items():
            if year <= HIN_DATA_END:
                periods["through_" + str(HIN_DATA_END)].append(values)
            else:
                periods["after_" + str(HIN_DATA_END)].append(values)
        for name, rows in periods.items():
            severe = sum(row["severe"] for row in rows)
            on_hin = sum(row["on_hin"] for row in rows)
            share = round(100 * on_hin / severe, 1) if severe > 0 else None
            results[name] = {"severe": severe, "on_hin": on_hin,
                             "share_pct": share}
            self.message(f"  Severe crashes on the HIN, {name}: "
                         f"{on_hin} of {severe} ({share}%)")
        return results              
    # ----- Split a list of numbers into 4 equal groups -----
    @staticmethod
    def quartile_breaks(values):
        """Return the 3 values that split a list into 4 equal groups."""
        ordered = sorted(values)
        size = len(ordered)
        return [ordered[size // 4], ordered[size // 2],
                ordered[(3 * size) // 4]]


    # ----- Equity test: crash rate by car-free share -----
    def equity_by_no_car(self):
        """Compare the severe crash rate across 4 groups of
        neighborhoods by % households without a car.
        Returns a list of 4 group results."""
        severe_layer = arcpy.management.MakeFeatureLayer(
            self.layers["crashes"], "severe_all", "IS_SEVERE = 1")[0]
        joined = self.fc("temp_bg_crash_join")
        result = arcpy.analysis.SpatialJoin(
            self.layers["block_groups"], severe_layer, joined,
            join_operation="JOIN_ONE_TO_ONE", match_option="INTERSECT")
        result = arcpy.management.Delete(severe_layer)

        crash_counts = {}
        with arcpy.da.SearchCursor(joined, ["GEOID", "Join_Count"]) as cursor:
            for geoid, joined_count in cursor:
                crash_counts[geoid] = joined_count
        result = arcpy.management.Delete(joined)
        # Store the counts on the block groups so they can be mapped
        years = self.end_year - self.start_year + 1
        existing = [field.name for field in
                    arcpy.ListFields(self.layers["block_groups"])]
        if "SEV_CRASH" not in existing:
            result = arcpy.management.AddFields(
                self.layers["block_groups"],
                [["SEV_CRASH", "LONG"], ["SEV_RATE", "DOUBLE"]])


        neighborhoods = []
        fields = ["GEOID", "POP", "PCT_NO_VEH", "SEV_CRASH", "SEV_RATE"]
        with arcpy.da.UpdateCursor(self.layers["block_groups"],
                                   fields) as cursor:
            for row in cursor:
                crashes = crash_counts.get(row[0], 0)
                row[3] = crashes
                # Yearly severe crashes per 10,000 residents
                if row[1] and row[1] > 0:
                    row[4] = round(crashes / row[1] / years * 10000, 2)
                else:
                    row[4] = None
                cursor.updateRow(row)
                # Only neighborhoods with residents and Census data count
                if row[1] and row[1] > 0 and row[2] is not None:
                    neighborhoods.append((row[2], row[1], crashes))

        # Split neighborhoods into 4 equal groups by % without a car
        breaks = self.quartile_breaks([n[0] for n in neighborhoods])
        groups = []
        bounds = [None] + breaks + [None]
        labels = ["Fewest car-free", "Second", "Third", "Most car-free"]
        for number in range(4):
            low, high = bounds[number], bounds[number + 1]
            members = [n for n in neighborhoods
                       if (low is None or n[0] >= low) and
                       (high is None or n[0] < high)]
            if not members:
                self.message(f"  {labels[number]}: no neighborhoods - "
                             "skipped")
                continue

            pop = sum(n[1] for n in members)
            crashes = sum(n[2] for n in members)
            rate = round(crashes / pop / years * 10000, 2) if pop else None
            pct_range = (f"{min(n[0] for n in members):.0f}-"
                         f"{max(n[0] for n in members):.0f}%")
            groups.append({"group": labels[number],
                           "no_car_range": pct_range,
                           "block_groups": len(members),
                           "residents": pop,
                           "severe_crashes": crashes,
                           "rate_per_10k_per_year": rate})
            self.message(f"  {labels[number]} ({pct_range} no car): "
                         f"{rate} severe crashes per 10,000 residents "
                         "per year")
        return groups

    # ----- Ward summary -----
    def severe_by_ward(self, top_rows):
        """Count severe crashes and top-10 places in each ward.
        Returns {ward: {...}} sorted by ward name."""
        name_field = self.ward_name_field()
        wards = []
        with arcpy.da.SearchCursor(self.layers["wards"],
                                   ["SHAPE@", name_field]) as cursor:
            for shape, name in cursor:
                wards.append((shape, name))

        results = {name: {"severe_crashes": 0, "top10_schools": 0,
                          "top10_metro": 0} for shape, name in wards}
        severe_layer = arcpy.management.MakeFeatureLayer(
            self.layers["crashes"], "severe_for_wards", "IS_SEVERE = 1")[0]
        with arcpy.da.SearchCursor(severe_layer, ["SHAPE@"]) as cursor:
            for (point,) in cursor:
                for shape, name in wards:
                    if shape.contains(point):
                        results[name]["severe_crashes"] += 1
                        break
        result = arcpy.management.Delete(severe_layer)
        for place_group, rows in top_rows.items():
            for row in rows[:10]:
                if row["WARD"] in results:
                    results[row["WARD"]][f"top10_{place_group}"] += 1
        # Highest-priority school in EACH ward, so no ward is overlooked.
        # Rows are already sorted by score, so the first match wins.
        for name in results:
            results[name]["top_school"] = ""
            results[name]["top_school_rank"] = None
            for row in top_rows.get("schools", []):
                if row["WARD"] == name and row["RANK"] > 0:
                    results[name]["top_school"] = row["NAME"].title()
                    results[name]["top_school_rank"] = row["RANK"]
                    break
            results[name]["top_metro"] = ""
            results[name]["top_metro_id"] = None
            for row in top_rows.get("metro", []):
                if row["WARD"] == name and row["RANK"] > 0:
                    results[name]["top_metro"] = row["NAME"].title()
                    results[name]["top_metro_id"] = row["PLACE_ID"]
                    break

        top_ids = [str(v["top_metro_id"]) for v in results.values()
                   if v["top_metro_id"] is not None]
        where = f"PLACE_ID IN ({','.join(top_ids)})"
        new_fc = self.fc("temp_top_metro_ward")
        result = arcpy.analysis.Select(self.layers["metro"], new_fc, where)
        self.swap_in(new_fc, self.fc("top_metro_ward"))
        results = dict(sorted(results.items()))
        csv_path = os.path.join(self.output_dir, "ward_summary.csv")
        with open(csv_path, "w", newline="", encoding="utf-8") as out_file:
            writer = csv.writer(out_file)
            writer.writerow(["WARD", "SEVERE_CRASHES", "TOP10_SCHOOLS",
                             "TOP10_METRO", "TOP_SCHOOL_IN_WARD",
                             "CITYWIDE_RANK", "TOP_METRO_IN_WARD"])
            for name, values in results.items():
                writer.writerow([name, values["severe_crashes"],
                                 values["top10_schools"],
                                 values["top10_metro"],
                                 values["top_school"],
                                 values["top_school_rank"],
                                 values["top_metro"]])
                self.message(f"  {name}: {values['severe_crashes']} severe "
                             f"crashes, {values['top10_schools']} top-10 "
                             f"schools; highest-priority school: "
                             f"{values['top_school']} "
                             f"(#{values['top_school_rank']} citywide)")
        self.message(f"  Ward summary saved to {csv_path}")
        return results
    

    # ===== Charts (matplotlib) =====

    # ----- Legend label for each line -----
    def chart_label(self, name):
        """Return a legend label such as 'Near schools (0.25 miles)'."""
        if name in self.zone_distances:
            return f"Near {name} ({self.zone_distances[name].lower()})"
        else:
            return "All of DC"
    # ----- Trend chart and top-10 charts -----
    def make_charts(self, trend, top_rows, hin_check=None):
        """Draw the trend chart and the top-10 bar charts.
        Returns a list of chart file paths."""
        charts = []
        years = sorted(trend["citywide"])

        # Chart 1: severe crashes per year
        fig, ax = plt.subplots(figsize=(8, 4.5))
        styles = {"citywide": "-", "schools": "--", "metro": ":"}
        for name, counts in trend.items():
            ax.plot(years, [counts[year] for year in years],
                    styles.get(name, "-"), marker="o", linewidth=2,
                    label=self.chart_label(name))

        ax.set_title("Fatal and major-injury pedestrian and bicyclist\n"
                     "crashes per year")
        ax.set_xlabel("Year")
        ax.set_ylabel("Severe crashes")
        ax.set_xticks(years)
        ax.set_ylim(top=200)
        ax.legend(loc="upper center")
        ax.grid(axis="y", alpha=0.3)
        fig.tight_layout()
        chart_path = os.path.join(self.output_dir, "chart_severe_trend.png")
        fig.savefig(chart_path, dpi=200)
        plt.close(fig)
        charts.append(chart_path)

        # Chart 2: top 10 places for each group
        for place_group, rows in top_rows.items():
            top = rows[:10]
            fig, ax = plt.subplots(figsize=(8, 4.5))
            # Rank number in front keeps two places with the same name apart
            names = [f"{row['RANK']}. {row['NAME'].title()[:28]}"
                     for row in reversed(top)]
            scores = [row["SCORE"] for row in reversed(top)]
            label = "Metro stations" if place_group == "metro" \
                else place_group
            on_hin = sum(1 for row in top if row["ON_HIN"] == "YES")
            all_share = (hin_check or {}).get(place_group, {}).get(
                "all_share_pct")
            short = "stations" if place_group == "metro" else place_group
            compare = f" (vs. {all_share:.0f}% of all {short})" \
                if all_share is not None else ""
            if on_hin == len(top) or on_hin == 0:
                # Every bar would be the same colour, so use one neutral
                # colour and say the finding in the subtitle instead
                ax.barh(names, scores, color="#5F6B7A")
                status = "All" if on_hin == len(top) else "None"
                subtitle = (f"{status} of the top {len(top)} are on DC's "
                            f"High Injury Network{compare}")
            else:
                # A mix: colour shows which places the HIN misses
                colors = ["#534AB7" if row["ON_HIN"] == "YES"
                          else "#D85A30" for row in reversed(top)]
                ax.barh(names, scores, color=colors)
                subtitle = (f"{on_hin} of {len(top)} on the High Injury "
                            f"Network{compare}\npurple = on HIN, "
                            "orange = missed by HIN")

            ax.set_title(f"Top 10 {label} by priority score\n{subtitle}",
                         fontsize=14)
            ax.set_xlabel("Priority score")
            fig.tight_layout()
            chart_path = os.path.join(self.output_dir,
                                      f"chart_top10_{place_group}.png")
            fig.savefig(chart_path, dpi=200)
            plt.close(fig)
            charts.append(chart_path)

        return charts
    
    # ----- Chart: share of severe crashes on the HIN -----
    def chart_hin_share(self, hin_share):
        """Line chart: % of severe crashes on the HIN each year.
        Returns the chart path."""
        years = [year for year in hin_share if isinstance(year, int)]
        shares = [hin_share[year]["share_pct"] for year in years]

        fig, ax = plt.subplots(figsize=(8, 4.5))
        ax.plot(years, shares, marker="o", linewidth=2, color="#534AB7")
        ax.axvline(HIN_DATA_END + 0.5, color="gray", linestyle="--")
        ax.text(HIN_DATA_END + 0.6, min(shares),
                "after the HIN\ndata window", color="gray")

        ax.set_title("Share of severe ped + bike crashes on DC's "
                     "High Injury Network")
        ax.set_xlabel("Year")
        ax.set_ylabel(f"% within {HIN_DISTANCE.lower()} of a HIN street")
        ax.set_xticks(years)
        ax.grid(axis="y", alpha=0.3)
        fig.tight_layout()
        chart_path = os.path.join(self.output_dir, "chart_hin_share.png")
        fig.savefig(chart_path, dpi=200)
        plt.close(fig)
        return chart_path

    # ----- Chart: crash rate by car-free share -----
    def chart_equity(self, groups):
        """Bar chart: severe crash rate by car-free neighborhood group.
        Returns the chart path."""
        labels = [f"{g['group']}\n({g['no_car_range']})" for g in groups]
        rates = [g["rate_per_10k_per_year"] for g in groups]

        fig, ax = plt.subplots(figsize=(8, 4.5))
        bars = ax.bar(labels, rates, color=["#CECBF6", "#AFA9EC",
                                            "#7F77DD", "#534AB7"])
        ax.bar_label(bars, fmt="%.1f")
        ax.margins(y=0.12)
        ax.set_title("Severe ped + bike crashes per 10,000 residents per "
                     "year,\nby share of households without a car")
        ax.set_ylabel("Rate per 10,000 residents per year")
        fig.tight_layout()
        chart_path = os.path.join(self.output_dir, "chart_equity.png")
        fig.savefig(chart_path, dpi=200)
        plt.close(fig)
        return chart_path


    # ----- Chart: severe crashes by ward -----
    def chart_wards(self, wards):
        """Bar chart: severe crashes per ward; darker bars are wards
        with at least one top-10 school. Returns the chart path."""
        names = list(wards)
        counts = [wards[name]["severe_crashes"] for name in names]
        colors = ["#534AB7" if wards[name]["top10_schools"] > 0
                  else "#AFA9EC" for name in names]

        fig, ax = plt.subplots(figsize=(8, 4.5))
        bars = ax.bar(names, counts, color=colors)
        ax.bar_label(bars)
        ax.margins(y=0.12)
        ax.set_title(f"Severe ped + bike crashes by ward, "
                     f"{self.start_year}-{self.end_year}\n"
                     "darker = ward has a top-10 priority school",
                     fontsize=14)
        ax.set_ylabel("Severe crashes")
        fig.tight_layout()
        chart_path = os.path.join(self.output_dir, "chart_wards.png")
        fig.savefig(chart_path, dpi=200)
        plt.close(fig)
        return chart_path
    # ===== STEP 2: run the whole analysis =====
    def analyze(self):
        """STEP 2: walking zones, crash counts, ranking, Vision Zero
        tests and charts. Returns a summary dictionary."""
        self.message("STEP 2: analysis")
        summary = {"trend": {}, "top": {}, "hotspot_places": {},
                   "hin_check": {}}
        hotspots = self.run_hotspots()

        for place_group in ["schools", "metro"]:
            zones = self.build_zones(place_group)
            self.layers[f"{place_group}_zones"] = zones
            stats, near_ids = self.crashes_by_zone(zones)
            context = self.place_context(place_group)
            on_hin = self.places_touching(zones, self.layers["hin"])
            ward_of = self.place_wards(place_group)
            rows = self.rank_places(place_group, zones, stats, context,
                                    on_hin, ward_of)
            summary["top"][place_group] = rows
            summary["trend"][place_group] = self.severe_by_year(near_ids)

            # Vision Zero: how many zones touch a hot spot, then vs. now
            for period, hotspot_fc in hotspots.items():
                hot = self.places_touching(zones, hotspot_fc, "Gi_Bin >= 2")
                summary["hotspot_places"][f"{place_group}_{period}"] = \
                    len(hot)

            # Compare: share of the top 10 vs. share of ALL places on HIN
            top10_on_hin = sum(1 for row in rows[:10]
                               if row["ON_HIN"] == "YES")
            all_on_hin = sum(1 for row in rows if row["ON_HIN"] == "YES")
            all_share = round(100 * all_on_hin / len(rows), 1)
            summary["hin_check"][place_group] = {
                "top10_on_hin": top10_on_hin,
                "all_on_hin": all_on_hin,
                "all_places": len(rows),
                "all_share_pct": all_share}
            self.message(f"  {place_group}: {top10_on_hin} of the top 10 "
                         f"touch the High Injury Network, compared with "
                         f"{all_on_hin} of all {len(rows)} ({all_share}%)")

        summary["trend"]["citywide"] = self.severe_by_year()
        summary["charts"] = self.make_charts(summary["trend"],
                                             summary["top"],
                                             summary["hin_check"])

        # Is severe danger moving off the High Injury Network?
        summary["hin_share"] = self.hin_share_by_year()
        summary["charts"].append(self.chart_hin_share(summary["hin_share"]))

        # Equity: severe crash rate by car-free share
        summary["equity"] = self.equity_by_no_car()
        summary["charts"].append(self.chart_equity(summary["equity"]))

        # Ward summary
        summary["wards"] = self.severe_by_ward(summary["top"])
        summary["charts"].append(self.chart_wards(summary["wards"]))


        # Save the Vision Zero numbers for the poster
        json_path = os.path.join(self.output_dir, "vision_zero_summary.json")
        with open(json_path, "w") as out_file:
            json.dump({"severe_per_year": summary["trend"],
                       "places_in_hotspots": summary["hotspot_places"],
                       "high_injury_network_check": summary["hin_check"],
                       "severe_share_on_hin": summary["hin_share"],
                       "equity_by_no_car_quartile": summary["equity"],
                       "by_ward": summary["wards"]},
                      out_file, indent=2)
        self.message(f"  Vision Zero summary saved to {json_path}")
        return summary



    # ===== STEP 3: export the maps (arcpy.mp) =====
    def export_maps(self, aprx_path):
        """Export every layout in the ArcGIS Pro project as PNG and PDF.
        Returns a list of exported file paths."""
        map_dir = os.path.join(self.output_dir, "maps")
        if not os.path.exists(map_dir):
            os.makedirs(map_dir)

        aprx = arcpy.mp.ArcGISProject(aprx_path)
        exported = []
        for layout in aprx.listLayouts():
            out_path = os.path.join(map_dir, layout.name.replace(" ", "_"))
            layout.exportToPNG(out_path + ".png", resolution=300)
            layout.exportToPDF(out_path + ".pdf")
            exported.append(out_path + ".png")
            self.message(f"  Exported layout: {layout.name}")
        return exported
    
    # ----- Save the messages to a log file -----
    def write_log(self):
        """Write all messages to a text file. Returns the file path."""
        if not os.path.exists(self.output_dir):
            os.makedirs(self.output_dir)
        log_path = os.path.join(self.output_dir, "run_log.txt")
        with open(log_path, "w") as log_file:
            log_file.write("\n".join(self.log))
        return log_path
    
# ===== Run the program =====
if __name__ == "__main__":
    home = os.path.dirname(os.path.abspath(__file__))
    analysis = SafeRoutesAnalysis(home, start_year=2019, end_year=2025)
    try:
        analysis.prepare_data()
        results = analysis.analyze()
        analysis.message("Charts:")
        for chart in results["charts"]:
            analysis.message(f"  {chart}")
        # Step 3 runs only if an ArcGIS Pro project (.aprx) is in the folder
        aprx_names = [name for name in os.listdir(home)
                      if name.lower().endswith(".aprx")]
        if aprx_names:
            aprx_file = os.path.join(home, aprx_names[0])
            analysis.message(f"Using ArcGIS Pro project {aprx_names[0]}")
            analysis.message("STEP 3: exporting maps")
            analysis.export_maps(aprx_file)
        else:
            analysis.message("No ArcGIS Pro project (.aprx) - maps skipped")
        analysis.message("Finished.")
    except requests.exceptions.RequestException as err:
        analysis.message(f"DOWNLOAD FAILED: {err}")
    except arcpy.ExecuteError:
        analysis.message(f"ARCPY TOOL FAILED: {arcpy.GetMessages(2)}")
    except Exception as err:
        analysis.message(f"ERROR: {type(err).__name__}: {err}")
    finally:
        print(f"Log saved to {analysis.write_log()}")
        

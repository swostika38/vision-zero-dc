# Author:  Swostika Khatiwada
# Email:   swostika@iastate.edu
# Date:    December 2026
# Course:  CRP 5560 - GIS Programming and Automation
#
# Overview:
# Python Toolbox for the Safe Routes to School project.
# It runs the SafeRoutesAnalysis class from safe_routes.py,
# which must be in the same folder as this toolbox.

import os
import sys
import importlib
import arcpy


# Make safe_routes.py (same folder as this toolbox) importable
TOOLBOX_DIR = os.path.dirname(os.path.abspath(__file__))
if TOOLBOX_DIR not in sys.path:
    sys.path.insert(0, TOOLBOX_DIR)
import safe_routes


class Toolbox:
    def __init__(self):
        """Define the toolbox."""
        self.label = "Safe Walks DC"
        self.alias = "safewalksdc"
        self.tools = [RunSafeWalks]
        

class RunSafeWalks:
    def __init__(self):
        """Define the tool."""
        self.label = "Run Safe Walks Analysis"
        self.description = ("Downloads DC crash, school, Metro, High Injury "
                            "Network and Census data, ranks schools and "
                            "Metro stations by crash risk and need, and "
                            "exports charts and maps.")

    def getParameterInfo(self):
        """Define the tool parameters."""
        start_year = arcpy.Parameter(
            displayName="Start year", name="start_year",
            datatype="GPLong", parameterType="Required", direction="Input")
        start_year.value = 2019

        end_year = arcpy.Parameter(
            displayName="End year", name="end_year",
            datatype="GPLong", parameterType="Required", direction="Input")
        end_year.value = 2025


        school_distance = arcpy.Parameter(
            displayName="Walking zone around schools",
            name="school_distance", datatype="GPLinearUnit",
            parameterType="Required", direction="Input")
        school_distance.value = "0.25 Miles"

        metro_distance = arcpy.Parameter(
            displayName="Walking zone around Metro stations",
            name="metro_distance", datatype="GPLinearUnit",
            parameterType="Required", direction="Input")
        metro_distance.value = "0.5 Miles"

        export_maps = arcpy.Parameter(
            displayName="Export maps from the current project",
            name="export_maps", datatype="GPBoolean",
            parameterType="Optional", direction="Input")
        export_maps.value = True

        return [start_year, end_year, school_distance, metro_distance,
                export_maps]
    
    def isLicensed(self):
        """The tool can always run."""
        return True

    def updateMessages(self, parameters):
        """Check that the years make sense before the tool runs."""
        start, end = parameters[0], parameters[1]
        if start.value and end.value:
            if start.value > end.value:
                end.setErrorMessage("End year must be after start year.")
            elif start.value < 2010:
                start.setWarningMessage("Older crash records may be "
                                        "less complete.")
        return
    
    def execute(self, parameters, messages):
        """Run Steps 1-3."""
        importlib.reload(safe_routes)
        analysis = safe_routes.SafeRoutesAnalysis(
            TOOLBOX_DIR,
            start_year=parameters[0].value,
            end_year=parameters[1].value,
            zone_distances={"schools": parameters[2].valueAsText,
                            "metro": parameters[3].valueAsText})

        try:
            analysis.prepare_data()
            results = analysis.analyze()
            if parameters[4].value:
                # "CURRENT" = the project open in ArcGIS Pro right now
                analysis.export_maps("CURRENT")
            else:
                analysis.message("Map export skipped")
        except arcpy.ExecuteError:
            arcpy.AddError(arcpy.GetMessages(2))
        except Exception as err:
            arcpy.AddError(f"{type(err).__name__}: {err}")
        finally:
            analysis.write_log()
        return
    

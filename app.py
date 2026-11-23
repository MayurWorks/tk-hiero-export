# Copyright (c) 2013 Shotgun Software Inc.
#
# CONFIDENTIAL AND PROPRIETARY
#
# This work is provided "AS IS" and subject to the Shotgun Pipeline Toolkit
# Source Code License included in this distribution package. See LICENSE.
# By accessing, using, copying or modifying this work you indicate your
# agreement to the Shotgun Pipeline Toolkit Source Code License. All rights
# not expressly granted therein are reserved by Shotgun Software Inc.

"""
Update the Hiero export to be Tank/Shotgun aware
"""
import re
import os
import sys
import shutil
import tempfile
import traceback

import sgtk
from sgtk.platform.qt import QtCore
from sgtk.platform import Application
from sgtk import TankError

import hiero.ui
import hiero.core
import hiero.exporters

from hiero.exporters import FnCopyExporter
from hiero.exporters import FnNukeShotExporter

# do not use tk import here, hiero needs the classes to be in their
# standard namespace, hack to get the right path in sys.path
sys.path.append(os.path.join(os.path.dirname(__file__), "python"))

from tk_hiero_export import (
    ShotgunCopyPlateExporter,
    ShotgunCopyPlateExporterUI,
    ShotgunCopyPlatePreset,
    ShotgunShotProcessor,
    ShotgunShotProcessorUI,
    ShotgunShotUpdater,
    ShotgunTranscodePreset,
    ShotgunNukeShotPreset,
    ShotgunAudioPreset,
    ShotgunShotUpdaterPreset,
    ShotgunTranscodeExporter,
    ShotgunNukeShotExporter,
    ShotgunAudioExporter,
    ShotgunShotProcessorPreset,
    ShotgunTranscodeExporterUI,
    ShotgunNukeShotExporterUI,
    ShotgunAudioExporterUI,
    ShotgunHieroObjectBase,
    COPY_PLATE_IMPORT_ERROR,
    ingest as slatex_ingest,
)

sys.path.pop()

# list keywords Hiero is using in its export substitution
HIERO_SUBSTITUTION_KEYWORDS = [
    "clip",
    "day",
    "DD",
    "event",
    "ext",
    "filebase",
    "fileext",
    "filehead",
    "filename",
    "filepadding",
    "fullbinpath",
    "fullday",
    "fullmonth",
    "MM",
    "month",
    "project",
    "projectroot",
    "sequence",
    "shot",
    "tk_version",
    "track",
    "user",
    "version",
    "YY",
    "YYYY",
]


class HieroExport(Application):
    def init_app(self):
        # let the shot exporter know when the first shot is being run
        self.first_shot = False
        self._register_exporter()

        # Menu commands (they appear in the engine's menu).
        for short_name, label, description, callback in (
            (
                "slatex_ingest_exr_plates",
                "SlateX: Ingest EXR Plates...",
                "Pick EXR sequences in a file browser; Shots and Sequences are "
                "matched or created in ShotGrid and the plates are published.",
                slatex_ingest.show_ingest_panel,
            ),
            (
                "slatex_ingest_active_sequence",
                "SlateX: Ingest Active Sequence",
                "Validate and ingest the active sequence: shots, plates, reference "
                "movies and starter scripts. No export dialog.",
                slatex_ingest.ingest_active_sequence,
            ),
            (
                "slatex_check_active_sequence",
                "SlateX: Check Active Sequence",
                "Run the ingest pre-flight checks on the active sequence and show "
                "the report. Changes nothing.",
                slatex_ingest.check_active_sequence,
            ),
            (
                "slatex_repair_plates",
                "SlateX: Repair Plates & Versions",
                "Register plates that are on disk but not published and fix "
                "mangled Version names, after showing exactly what will change.",
                slatex_ingest.repair_plates,
            ),
        ):
            self.engine.register_command(
                label,
                (lambda cb=callback: cb(self)),
                {"short_name": short_name, "description": description},
            )

        # Say right at startup whether the ingest is usable, or why not.
        slatex_ingest.log_health(self, COPY_PLATE_IMPORT_ERROR)

    @property
    def context_change_allowed(self):
        """
        Specifies that context changes are allowed.
        """
        return True

    def get_default_encoder_name(self):
        """Returns the default encoder for use in quicktime generation.

        The value returned is dependent on the platform and the version of
        Hiero/NukeStudio being used.

        The "mov32" encoder does not work in newer versions of Hiero/NukeStudio
        (10.0v2 or greater) where there is no dependency on the Qt desktop
        application.

        :return: The name of the default encoder to use for this platform
            and version of Hiero/NukeStudio
        :rtype: str
        """

        if sgtk.util.is_linux():
            encoder_name = "mov64"
        else:
            encoder_name = "mov32"
            try:
                import nuke

                if nuke.NUKE_VERSION_MAJOR >= 10 and nuke.NUKE_VERSION_RELEASE > 1:
                    # newer version of nuke without access to desktop Qt
                    encoder_name = "mov64"
            except ImportError:
                # can't import nuke. older version of Hiero
                pass

        return encoder_name

    def get_nuke_version_tuple(self):
        """
        Returns a tuple of the nuke version for comparing against using python's
        handy tuple comparison.

        Usage example::

            # see if the current version is >= Nuke 10.5v1
            if app.get_nuke_version_tuple() >= (10, 5, 1):
                ...
        """

        import nuke

        return (
            nuke.NUKE_VERSION_MAJOR,
            nuke.NUKE_VERSION_MINOR,
            nuke.NUKE_VERSION_RELEASE,
        )

    def _register_exporter(self):
        """
        Set up this app with the hiero exporter frameworks
        """
        # register our app with the base class that all custom hiero objects derive from.
        ShotgunHieroObjectBase.setApp(self)

        hiero.core.taskRegistry.registerTask(
            ShotgunShotUpdaterPreset, ShotgunShotUpdater
        )
        hiero.core.taskRegistry.registerTask(
            ShotgunTranscodePreset, ShotgunTranscodeExporter
        )
        hiero.core.taskRegistry.registerTask(
            ShotgunNukeShotPreset, ShotgunNukeShotExporter
        )
        hiero.core.taskRegistry.registerTask(ShotgunAudioPreset, ShotgunAudioExporter)
        if ShotgunCopyPlatePreset is not None:
            hiero.core.taskRegistry.registerTask(
                ShotgunCopyPlatePreset, ShotgunCopyPlateExporter
            )
        else:
            # Never degrade silently: without this exporter plates are copied by
            # Hiero's stock task and are NOT published to ShotGrid.
            self.log_error(
                "PLATE PUBLISHING IS DISABLED: sg_copy_plate_export failed to import.\n%s"
                % COPY_PLATE_IMPORT_ERROR
            )
        hiero.core.taskRegistry.registerProcessor(
            ShotgunShotProcessorPreset, ShotgunShotProcessor
        )

        hiero.ui.taskUIRegistry.registerTaskUI(
            ShotgunTranscodePreset, ShotgunTranscodeExporterUI
        )
        hiero.ui.taskUIRegistry.registerTaskUI(
            ShotgunNukeShotPreset, ShotgunNukeShotExporterUI
        )
        hiero.ui.taskUIRegistry.registerTaskUI(
            ShotgunAudioPreset, ShotgunAudioExporterUI
        )
        if ShotgunCopyPlatePreset is not None and ShotgunCopyPlateExporterUI is not None:
            hiero.ui.taskUIRegistry.registerTaskUI(
                ShotgunCopyPlatePreset, ShotgunCopyPlateExporterUI
            )
        hiero.ui.taskUIRegistry.registerProcessorUI(
            ShotgunShotProcessorPreset, ShotgunShotProcessorUI
        )

        # Add our default preset
        self._old_AddDefaultPresets_fn = hiero.core.taskRegistry._defaultPresets
        hiero.core.taskRegistry.setDefaultPresets(self._add_default_presets)

    def add_default_presets(self, overwrite=False):
        """Create the default export presets (used by the ingest command)."""
        self._add_default_presets(overwrite)

    def _add_default_presets(self, overwrite):
        """
        Hiero std method to add new exporter presets.
        Passed in to hiero.core.taskRegistry.setDefaultPresets() as a function pointer.
        """
        # add all built-in defaults
        self._old_AddDefaultPresets_fn(overwrite)

        # Add Shotgun template
        name = self.get_setting("ingest_preset_name")
        localpresets = [
            preset.name() for preset in hiero.core.taskRegistry.localPresets()
        ]

        # only add the preset if it is not already there - or if a reset to defaults is requested.
        if overwrite or name not in localpresets:
            self.install_ingest_preset()

    def copy_template(self):
        """The template plates are copied to: ``template_copy_path``, but the
        old p<version> plate template (``p001/exr/str_scEP_1_<Shot>_plate_p001
        .####.exr``) is swapped for ``shot_plate`` (``<Shot>.####.exr``), so
        the plate name never changes."""
        return slatex_ingest.copy_template(self)

    def ingest_preset_paths(self):
        """
        The (script, plate MOV, plate copy) export paths of the ingest preset,
        translated from the template_nuke_script_path, template_plate_path and
        template_copy_path templates into Hiero export strings.
        """
        plate_template = self.get_template("template_plate_path")
        script_template = self.get_template("template_nuke_script_path")
        copy_template = self.copy_template()

        # call the hook to translate them into hiero paths, using hiero keywords
        plate_hiero_str = self.execute_hook(
            "hook_translate_template", template=plate_template, output_type="plate"
        )
        plate_hiero_str = slatex_ingest.plate_mov_hiero(self, plate_hiero_str)
        self.log_debug("Translated %s --> %s" % (plate_template, plate_hiero_str))

        script_hiero_str = self.execute_hook(
            "hook_translate_template",
            template=script_template,
            output_type="script",
        )
        self.log_debug("Translated %s --> %s" % (script_template, script_hiero_str))

        copy_hiero_str = self.execute_hook("hook_translate_template", template=copy_template, output_type='copy')
        self.log_debug("Translated %s --> %s" % (copy_template, copy_hiero_str))

        # check so that no unknown keywords exist in the templates after translation
        self._validate_hiero_export_template(plate_hiero_str)
        self._validate_hiero_export_template(script_hiero_str)
        self._validate_hiero_export_template(copy_hiero_str)
        return script_hiero_str, plate_hiero_str, copy_hiero_str

    def install_ingest_preset(self):
        """(Re)build the ingest preset from the templates, replacing only it.
        Returns the new preset."""
        name = self.get_setting("ingest_preset_name")
        script_hiero_str, plate_hiero_str, copy_hiero_str = self.ingest_preset_paths()

        # Set the quicktime defaults per our hook
        file_type, file_options = self.execute_hook(
            "hook_get_quicktime_settings", for_shotgun=False
        )
        properties = {
            "exportTemplate": (
                (
                    script_hiero_str,
                    ShotgunNukeShotPreset("", {"readPaths": [copy_hiero_str.replace(os.sep, "/")], "writePaths": []}),
                ),
                (
                    plate_hiero_str,
                    ShotgunTranscodePreset(
                        "", {"file_type": file_type, file_type: file_options}
                    ),
                ),
                (
                    copy_hiero_str,
                    (ShotgunCopyPlatePreset or FnCopyExporter.CopyPreset)(
                        "", {}
                    ),
                ),
            )
        }
        preset = ShotgunShotProcessorPreset(name, properties)
        hiero.core.taskRegistry.removeProcessorPreset(name)
        hiero.core.taskRegistry.addProcessorPreset(name, preset)
        return preset

    def _validate_hiero_export_template(self, template_str):
        """
        Validate that a template_str only contains Hiero substitution keywords or custom
        keywords created via the resolve_custom_strings hook.
        """
        # build list of valid tokens
        custom_substitution_keywords = [
            x["keyword"] for x in self.get_setting("custom_template_fields")
        ]
        valid_substitution_keywords = (
            HIERO_SUBSTITUTION_KEYWORDS + custom_substitution_keywords
        )
        hiero_resolver_tokens = ["{%s}" % x for x in valid_substitution_keywords]
        # replace all tokens we know about in the template
        for x in hiero_resolver_tokens:
            template_str = template_str.replace(x, "")

        # find any remaining {xyz} tokens in the template
        regex = r"(?<={)[a-zA-Z_ 0-9]+(?=})"
        key_names = re.findall(regex, template_str)
        if len(key_names) > 0:
            raise TankError(
                "The configuration template '%s' contains keywords %s which are "
                "not recognized by Hiero. Either remove them from the sgtk template "
                "or adjust the hook that converts a template to a hiero export "
                "path to convert these fields into fixed strings or hiero "
                "substitution tokens." % (template_str, ",".join(key_names))
            )

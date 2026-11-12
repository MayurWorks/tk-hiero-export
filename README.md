[![GitHub release (latest by date including pre-releases)](https://img.shields.io/github/v/release/nfa-vfxim/tk-hiero-export?include_prereleases)](https://github.com/nfa-vfxim/tk-hiero-export) 
[![GitHub issues](https://img.shields.io/github/issues/nfa-vfxim/tk-hiero-export)](https://github.com/nfa-vfxim/tk-hiero-export/issues) 


# Shotgun Export <img src="icon_256.png" alt="Icon" height="24"/>

App that adds Shotgun awareness to Nuke Studio's sequence export.  It adds a new processor that will use the configuration to determine paths for Nuke scripts and plates.  It also will use the tags to determine Shotgun Shot status and task templates to create/update the Shots in Shotgun.

> Supported engines: tk-hiero, tk-nuke

## Requirements

| ShotGrid version | Core version | Engine version |
|------------------|--------------|----------------|
| -                | v0.18.124    | -              |

## Configuration

### Strings

| Name                    | Description                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                       | Default value                      |
|-------------------------|---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------|------------------------------------|
| `default_task_template` | The default shot task template to use when the app is creating new shots in Shotgun. This setting is presented in the Custom Shotgun Export UI and you can change it prior to running the export if you want.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                     | 2D Shot                            |
| `default_task_filter`   | A filter that will return the task in the Shot that publishes will be registered against.  This value must be a valid filter that can be passed to the find method of the Shotgun api, without a condition for entity (a value linking entity to the Shot will be added at publish time).  If the filter contains a condition in the form ['step.Step.code', 'is', VALUE], then whatver VALUE is will be used by the default translate_template hook as the value to use when expanding {Step} in the publish templates.  If the filter results in a single task, then any publishes created by the app will be associated with that task.  Otherwise they will only be associated with the Shot. | [['step.Step.code', 'is', 'Comp']] |


### Tank types

| Name                              | Description                                                                 | Default value |
|-----------------------------------|-----------------------------------------------------------------------------|---------------|
| `audio_published_file_type`       | The string value of the Published File/Tank Type used for published audio.  | Hiero Audio   |
| `plate_published_file_type`       | The string value of the Published File/Tank Type used for published plates. | Hiero Plate   |
| `nuke_script_published_file_type` | The string value of the Published File/Tank Type used for Nuke scripts.     | Nuke Script   |


### Lists

| Name                              | Description                                                                                                                                                                                                                                                                                                                                                                                      | Default value |
|-----------------------------------|--------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------|---------------|
| `nuke_script_toolkit_write_nodes` | A list of dictionaries in which you define the Sgtk write nodes that will be added to the published nuke scripts. Each dictionary entry needs to have the following keys: channel - the value for the 'output' knob in the created node. name - the profile name of the write node to create.                                                                                                    |               |
| `custom_template_fields`          | A list of custom strings to add to Hiero's resolver. Each item is a dictionary specifying the keyword to be replaced and a description for that keyword that will show up in the tooltip for the export tree.  A valid entry will look like '{keyword: a_keyword, description: This is a keyword}'. Each keyword needs to be translated to a resolved string by the resolve custom strings hook. | []            |


### Hooks

| Name                          | Description                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                | Default value                |
|-------------------------------|------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------|------------------------------|
| `hook_translate_template`     | Called when a template needs to be translated into a Hiero style replacement string.  First argument is the template to translate. Second argument is a string describing the type of template being translated. The return value is the translated string.                                                                                                                                                                                                                                                                                                                                                                                                | hiero_translate_template     |
| `hook_upload_thumbnail`       | Called when a thumbnail needs to be uploaded to Shotgun for a Hiero source.  First argument is a dictionary that is the Shotgun entity to upload for.  The second argument is the Hiero Source to get the thumbnail from. The third argument is the Hiero TrackItem that the source was pulled from.  The TrackItem may be None when the thumbnail does not correspond to an item from a timeline.                                                                                                                                                                                                                                                         | hiero_upload_thumbnail       |
| `hook_get_shot`               | Called to return the shot to update cut information for. The first argument is the Hiero export Task object. The second argument is the hiero.core.TrackItem that is driving shot creation. The third argument is a data dictionary that can be used to pass data between different calls to shot create.<br>The return value is a data dictionary for the shot, whose id will be updated.  Cut information will be merged into this dictionary before Shotgun update is called on the shot. The default implementation creates or looks up a sequence named after the Hiero Sequence being exported and links that to the shot via the sg_sequence field. | hiero_get_shot               |
| `hook_pre_export`             | Called prior to starting shotgun's shot processor. It can be used to clear out caches and do other specific initializations.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                               | hiero_pre_export             |
| `hook_resolve_custom_strings` | Called when resolving custom items added to the Hiero resolver via the custom_template_fields setting.  The first argument is the keyword being resolved and the second argument is the Hiero task being run.<br>The return value is the resolved string value for the keyword.                                                                                                                                                                                                                                                                                                                                                                            | hiero_resolve_custom_strings |
| `hook_get_quicktime_settings` | Called when generating the default settings for creating a quicktime.  The argument is a boolean that is True when the resulting quicktime is only for upload to Shotgun and False when the settings are used for a default Quicktime transcode.<br>The return value is a tuple of two items.  The first is a string that is the file_type for the Nuke write node that will be generated.  The second is a dictionary where the keys are knob names for the write node, and the values are the corresponding node values.                                                                                                                                 | hiero_get_quicktime_settings |
| `hook_update_version_data`    | Called before creating a Version in Shotgun for a transcode. The default values for the version will already be filled in in the version_data dictionary.  Modify this dictionary to change what will be passed as an argument to the Shotgun API create call.                                                                                                                                                                                                                                                                                                                                                                                             | hiero_update_version_data    |
| `hook_post_version_creation`  | Called after the Version entity is created. The hook is provided the new entity data dictionary which will include the ID number of the entity that was created.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                           | hiero_post_version_creation  |
| `hook_get_extra_publish_data` | Called before creating a PublishedFile in Shotgun for a transcode. This hook should return None if there is no extra info to associate with the published file, or a dictionary that is compatible with the Shotgun API's update method.                                                                                                                                                                                                                                                                                                                                                                                                                   | hiero_get_extra_publish_data |
| `hook_customize_export_ui`    | Called during initialization of the export UI. Provides methods for defining custom UI properties on presets, initializing and injecting custom widgets into the exporter, and setting up custom widgets to make use of property UI widgets.                                                                                                                                                                                                                                                                                                                                                                                                               | hiero_customize_export_ui    |
| `hook_update_shot`            | Called during SG shot processing. Provides methods for managing if and how the Shot's entity in updated, and if and how creation of the Shots filesystem structure happens during export.                                                                                                                                                                                                                                                                                                                                                                                                                                                                  | hiero_update_shot            |
| `hook_update_cuts`            | Called during SG shot processing. Provides methods for managing if and how Cuts and CutItems are created and updated.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                      | hiero_update_cuts            |


### Templates

| Name                        | Description                                                                                                                                                                | Default value | Fields |
|-----------------------------|----------------------------------------------------------------------------------------------------------------------------------------------------------------------------|---------------|--------|
| `template_plate_path`       | A reference to a template which specifies the directory to publish shot plates to.  The translate template hook must understand how to translate this to Hiero keywords.   |               |        |
| `template_copy_path`        | A reference to a template which specifies the directory to publish shot plates to.  The translate template hook must understand how to translate this to Hiero keywords.   |               |        |
| `template_nuke_script_path` | A reference to a template which specifies what published nuke scripts will be named.  The translate template hook must understand how to translate this to Hiero keywords. |               |        |
| `template_render_path`      | A reference to a template which specifies what renders will be named. The translate template hook must understand how to translate this to Hiero keywords.                 |               |        |
| `template_version`          | String template that specifies how to format the Hiero tk_version token as a version string for tk.                                                                        |               |        |

## SlateX: Ingest EXR Plates (file-browser panel)

Hiero menu → **SlateX: Ingest EXR Plates...**

1. Pick EXR sequences (or whole folders) in the browser on the left, or drag them in. A single frame stands for its whole sequence.
2. Each plate becomes a row: Sequence, Shot, frame range, size (read from the EXR header), and whether the Shot exists, is new, or has a problem. The Sequence is learned from Shots already in ShotGrid (STRM_E1_* → EP_1), then the `E<n>` → `EP_<n>` rule, then the parent folder name.
3. With *Ingest automatically* on (setting `ingest_auto_start`), rows without errors start straight away. Missing Shots/Sequences are created by the normal ingest. Red rows are held back; fix the name in the table and they re-check.

The panel builds one Hiero timeline per ShotGrid Sequence (bin "Ingest <date time>") and runs the same ingest as "Ingest Active Sequence", so the gate, plate publish, report and Note are identical. Settings: `ingest_auto_start`, `ingest_sequence_rules`, `ingest_strip_suffix`, `ingest_browse_root`.

## Plate QC, cut lists and headless ingest

### Plate QC
Runs on every plate added to the ingest panel (in the background; the **QC** column fills in) and in
`sx-ingest`. Reads only file sizes, EXR headers and offset tables, so it is quick even on 4K plates.

| Level | Finds |
|---|---|
| error (the plate is not ingested) | a frame cut short (interrupted copy or render), an unreadable frame, resolution or pixel aspect changing inside the plate, no R/G/B channels |
| warning | frames far smaller than the rest (black or damaged), a frame identical to the one before (held or duplicated), channels or compression changing, plate fps not the project's |
| note | first frame not 1001, overscan, source timecode, size not the project format |

Settings: `ingest_qc` (on), `ingest_expected_first_frame` (1001). Missing and empty frames are reported by the ingest checks, as before.

### Editorial cut lists
**Load cut list...** in the panel (or drop the file on it), or `sx-ingest run --cut`. Reads CMX3600 **EDL**
(Avid, Resolve, Premiere), **FCP 7 XML** (Premiere / Resolve "XML"), **FCPX XML** and **OTIO**.

- **Shot names:** each event's shot is found in its locator, clip name, file name or reel, using the studio's shot-code pattern or a Shot that already exists in ShotGrid.
- **Cut range:** set from the plate's own **EXR timecode** when it has one, else from the handles (`ingest_default_handles`, or the sheet's Handles). A plate shorter than the cut is an error.
- **What gets set:** cut in/out and **cut order** on the Shot. A Shot whose range changed is **re-cut**, and the report says so. A new **Cut revision** is named after the list, with CutItems in edit order and record frames and timecodes.
- **Shots without a plate:** shots in the edit that aren't in the table are looked for under `ingest_plate_roots` (folders separated by `:`) and the last folder you added. The ones still not found are listed.
- **Sheet instead of a cut list:** a sheet can carry `Cut In`, `Cut Out` and `Cut Order` columns instead.

### Headless ingest: `bin/sx-ingest`
The panel's fast ingest without Hiero. It uses the same code (`ingest_service.py`) and the same settings, read from the project's configuration.

    sx-ingest run   --project storm --sheet shots.xlsx [--cut cut_v012.edl] [--plates DIR ...] [--dry-run]
    sx-ingest watch /OSMOR/jobs/SlateX/ingest_dropbox/storm --project storm --sg-env ~/.sx/ingest.env
    sx-ingest qc    /OSMOR/.../STRM_E1_0010          # QC only, no ShotGrid
    sx-ingest cut   cut_v012.edl                    # what a cut list holds, no ShotGrid

- **Login:** a script-key file (`--sg-env`, with `SHOTGRID_URL`, `SCRIPT_NAME`, `SHOTGRID_API_KEY` and optionally `SHOTGRID_HTTP_PROXY`). Without it, sx-ingest uses whoever is logged in to ShotGrid Desktop on that machine. A watch folder on a server needs the script key.
- **tk-core:** `--core`, or `$SX_TK_CORE`, or the newest core Desktop has cached under `~/.shotgun`, or the shared bundle cache.
- **Report:** every run writes `ingest_report.html` and `ingest_report.json`, by default to `~/.shotgun/logs/sx_ingest/<time>/`. The panel's **Open report** button shows the same report for the last panel ingest.
- **Exit codes:** 0 when everything was ingested, 2 when some plates were not, 1 on error.
- **Watch folder:** drop `name.csv` / `name.xlsx` and/or `name.edl` (the same name means they go together). After `--settle` seconds without changes they are ingested, then moved with their report to `_done/` (everything ingested) or `_failed/` (something wasn't, or the run crashed: see `error.txt`). Only one watcher can run per folder. `resources/sx-ingest-watch.service` runs it as a systemd service.

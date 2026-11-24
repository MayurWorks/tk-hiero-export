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
| `template_plate_path`       | The plate's review MOV, `Plates/<Sequence>/<Shot>/mov/HD/<Shot>.mov` (`hiero_plate_path`); its file name is the Version name. The translate template hook must understand how to translate this to Hiero keywords. |               |        |
| `template_copy_path`        | Where plates are copied and published, `Plates/<Sequence>/<Shot>/<Shot>.####.exr` (`shot_plate`), by the fast ingest and the Hiero export. The translate template hook must understand how to translate this to Hiero keywords. |               |        |
| `template_nuke_script_path` | A reference to a template which specifies what published nuke scripts will be named.  The translate template hook must understand how to translate this to Hiero keywords. |               |        |
| `template_render_path`      | A reference to a template which specifies what renders will be named. The translate template hook must understand how to translate this to Hiero keywords.                 |               |        |
| `template_version`          | String template that specifies how to format the Hiero tk_version token as a version string for tk.                                                                        |               |        |

## SlateX: Ingest EXR Plates (file-browser panel)

Hiero menu → **SlateX: Ingest EXR Plates...**

1. Pick EXR sequences (or whole folders) in the browser on the left, or drag them in. A single frame stands for its whole sequence.
2. Each plate becomes a row: Sequence, Shot, frame range, size (read from the EXR header), and whether the Shot exists, is new, or has a problem. The Sequence is learned from Shots already in ShotGrid (STRM_E1_* → EP_1), then the `E<n>` → `EP_<n>` rule, then the parent folder name.
3. With *Ingest automatically* on (setting `ingest_auto_start`), rows without errors start straight away. Missing Shots/Sequences are created by the normal ingest. Red rows are held back; fix the name in the table and they re-check.

The panel builds one Hiero timeline per ShotGrid Sequence (bin "Ingest <date time>") and runs the same ingest as "Ingest Active Sequence", so the gate, plate publish, report and Note are identical. Settings: `ingest_auto_start`, `ingest_sequence_rules`, `ingest_strip_suffix`, `ingest_browse_root`.

### Bulk ingest from a shot sheet (.xlsx / .csv)

Four columns are enough (template: `resources/shot_sheet_minimal.csv`; every column: `resources/shot_sheet_template.csv`):

| Column | What goes in it |
| --- | --- |
| **Sequence** | `EP_3`. `EP3`, `ep_3`, `3` and an empty cell all become `EP_3`: the Shot's existing Sequence, else the one its name gives (`STRM_E3_*` → `EP_3`). A new episode follows the existing spelling (`EP3` next to `EP_1` → `EP_3`). Each conversion is noted on the row. |
| **Shot** | `STRM_E3_0214`. The plate is renamed to it, whatever the source files are called (camera names are fine). |
| **Scope of Work** | Written to the Shot's own **Scope of Work** field (`sg_scope_of_work`, set by `review_scope_field`) and the slate's VFX Scope Of Work. The field is created by nfa-shotgrid-project-creator (`ensure_schema.py`). If it's missing, every row with a scope says "Scope of Work NOT saved", and `sx-ingest doctor` fails. |
| **Plate path** | Any header containing path / exr / plate / folder / location / source. The value can be the plate's folder, any one frame, `X.####.exr`, `X.%04d.exr`, a Nuke Read's text (`X.####.exr 1001-1100`), `X.[1001-1100].exr` or a quoted path. |

Optional **Description** (or **Shot Description**) goes to the Shot's own Description and the slate's Shot Description. An empty cell never clears what production typed in ShotGrid, and the slate then uses ShotGrid's Description. Notes are never touched.

The columns the ingest reads (Shot, plate path, Sequence, Status, Handles, Cut…) never print on the slate as extra fields. A plate's source path never reaches a client slate. Any other column does print, as an optional slate field (`Lens: 35mm`).

- **Panel:** **Load shot sheet…** (or drop the file on the panel), check the rows, then ingest. Tick *Dry run (preview only)* first to see what would happen.
- **Headless:** `sx-ingest run --project storm --sheet shots.xlsx [--dry-run]`.

## Parallel ingest
Steps that do not depend on each other run at the same time:

1. **Sequences and Shots** in ShotGrid, in batches. Every later step needs them, so they come first (seconds).
2. Then **`ingest_parallel_shots` shots at once** (default 3), each: the **Version**, then its **review MOV job**, handed to the renderer at once and rendering *from the source frames* **while** the plate is **copied**; then the plate **PublishedFile**, linked to the Version. Copy threads (`ingest_copy_workers`, 8) are shared between those shots, at least 2 each.
3. The **Cut**.

The MOVs go to **one** background worker that takes jobs as they are written (a spool folder; `review_workers` Nuke renders at a time), or to Deadline one job each, so the first MOV renders while later plates are still copying. A MOV job carries the project copy too (`plate_project`): a retry after the delivery drive is gone reads that. A copy that renumbers (Start frame) renders its MOV from the copy, after it. Plates used in place are registered before their Version (no Version without a plate).

**Hiero export path** (Fast ingest unticked): the Hiero export only does what needs Hiero - the Shot updates in timeline order, the comp scripts and the Cut - and starts as soon as the Shots exist; the MOVs (with the Netflix slate) and plate copies run in the parallel engine at the same time. `ingest_hiero_renders: true` gives back the old export where Hiero transcodes and copies one task after the other.

## Faster MOV upload
A ProRes 4444 12-bit review MOV is hundreds of MB per shot, and ShotGrid transcodes whatever it receives for the web anyway. The review render therefore writes a second, small H.264 file (`<Shot>_h264.mov`, same slate and burn-ins) in the same Nuke pass, and uploads that to the Version; the ProRes master stays in `mov/HD/` and is the Version's Path to Movie. A dropped upload is retried (3 tries). The job file and the log carry `render_seconds`, `upload_seconds`, `upload_mb` and MB/s, so the slow part is measured, not guessed. `review_upload_proxy: none` uploads the master as before; no proxy is made when `review_codec` is already h264 or a studio slate `.nk` writes the MOV. Applies to the fast ingest, Re-render MOVs and Send to Review from Nuke.

## The first Nuke script's colour
Hiero writes its own project's colour settings (usually nuke-default) into the Root of the starter script. The ingest now writes the project's OCIO config instead (`sg_color_pipeline` Shot > Project; aces_1.2 unless the project is `rec709_sdr`), drops the nuke-default LUT knobs so Nuke uses the config's defaults, and removes `linear` / `sRGB` colourspaces from float Reads (tk-nuke-projectsettings sets the plate colourspace on open). See `nuke_script_color.py`.

## Frame numbering the panel understands
`name.1001.exr`, `name_1001.exr` and `name-1001.exr` are all the same kind of sequence (a picked frame, a folder, `name_####.exr`, `name_%04d.exr`, a shot-sheet Plate column). Whatever the source numbering, the ingested plate is `<Shot>.####.exr` and its PublishedFile is named without the frame token. For the Hiero export path the clip is loaded with the `####` pattern, then `%04d`, then the first frame, and the first form that reads every frame is used; if none does, the row says which forms were tried.

## Where plates and review MOVs go

Every ingest copies the plate into the project, named after the shot, whatever the client called it:

```
Projects/Plates/EP_3/STRM_E3_0214/STRM_E3_0214.####.exr     the plate (template shot_plate)
Projects/Plates/EP_3/STRM_E3_0214/mov/HD/STRM_E3_0214.mov   review MOV, uploaded to the Version
Projects/Plates/EP_3/STRM_E3_0214/mov/4K/STRM_E3_0214.mov   with review_formats: HD,4K
Projects/Plates/EP_3/STRM_E3_0214/_old/<date_time>/         a plate that was replaced
```

- **Fast ingest** (default) copies the frames 8 at a time (`ingest_copy_workers`) into a hidden staging folder, checks every size, then moves them into place - a failed copy leaves nothing behind. The PublishedFile ("Plate") and the Version (`STRM_E3_0214`) point at the copy; the source is left alone. With **Start frame** ticked the copy is renumbered (cut in/out follow).
- **Full Hiero export** (Fast ingest unticked) copies to the same names: `template_copy_path` is `shot_plate`. The panel rebuilds the ingest export preset by itself when it still points at old paths. Scope of Work and Description are written to the Shot by the export's Shot updater with the same rules as the fast ingest (scope to `review_scope_field` only when the Shot has it, never into Description; a blank value never clears ShotGrid): the panel puts them on an `SX shot text` tag of the track item and keeps them for the session (`ingest_options.shot_text_for`).
- **Same plate again**: nothing is copied, the existing publish is reused. **Another plate already there**: that shot stops, unless **Replace existing plates** is ticked (never remembered) - then the old frames go to `_old/<date_time>/`, the new plate is published as the next version, and the Version gets the new frames and a new MOV.
- **Keep plates where they are** publishes the EXRs in place (the old behaviour) - only for plates that already sit in their final location. `sx-ingest run --in-place` does the same headless.
- Nuke's project settings read plates from `shot_plate`, so a shot opened in Nuke finds the copied plate on its own.

## Review MOV: the Netflix slate

`render_review.py` (Nuke `-t`, in the background) builds the same graph as the studio's slate script:
plate (ACEScg) → fitted to HD (UHD when a 4K MOV is wanted; a 4448x3096 plate is pillarboxed, never cropped) → burn-ins → the **Netflix VFX Template Slate** group → Write (mov, Apple ProRes 4444 12-bit, `Output - Rec.709`).

- The slate group is the studio's own, from `script_struct.nk`: `resources/review/netflix_slate.nk` (`SX_NETFLIX_SLATE`, Netflix template v0.0.6). Its fields are filled per shot: Show, Submitting For, Version Name, Date, Shot Types, Shot Description, VFX Scope Of Work, Submission Note, Vendor, Shot Name, Episode, Sequence Name, Scene, Frames (slate frame - last (duration)), Media Color, and up to six optional fields (Cut In/Out, Handles, Plate size @ fps, then any other shot-sheet columns). Empty fields are hidden, as in the template. Shot-sheet columns map by name: *Shot Types*, *Shot Description*, *Submission Note* (or *Notes*), *Scene*, *Episode*, *Vendor*, *Show*, *Media Color*.
- The slate is the frame before the plate (1000 for a 1001 plate) and shows a frame of the shot from the middle of the cut.
- Burn-ins on every plate frame, as in the studio script: logo + vendor (top left), version name (top centre), date (top right), submission note (bottom left), timecode (bottom centre), frame (bottom right), Open Sans.
- Settings: `review_slate_nk`, `review_codec` (`prores4444`, `prores422hq`, `h264`), `review_upload_proxy` (`h264` default, or `none`), `review_formats` (`HD`, `HD,4K`), `review_vendor`, `review_vendor_logo`, `review_media_color`, `review_show`, `review_burnins`. The slate fonts are Liberation Sans from `/usr/share/fonts`.
- **Test MOV render** in the panel renders a colour-bars MOV with this slate and prints any warning (font, codec, slate group) - the quickest check on a new workstation or Nuke.
- If the slate group cannot be loaded, the MOV still renders with the built-in slate and the job log says why.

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
    sx-ingest doctor --project storm --shot STRM_E3_0214 --expect-config 6a3ea1a   # live set-up check

- **Login:** a script-key file (`--sg-env`, with `SHOTGRID_URL`, `SCRIPT_NAME`, `SHOTGRID_API_KEY` and optionally `SHOTGRID_HTTP_PROXY`). Without it, sx-ingest uses whoever is logged in to ShotGrid Desktop on that machine. A watch folder on a server needs the script key.
- **tk-core:** `--core`, or `$SX_TK_CORE`, or the newest core Desktop has cached under `~/.shotgun`, or the shared bundle cache.
- **Report:** every run writes `ingest_report.html` and `ingest_report.json`, by default to `~/.shotgun/logs/sx_ingest/<time>/`. The panel's **Open report** button shows the same report for the last panel ingest.
- **Exit codes:** 0 when everything was ingested, 2 when some plates were not, 1 on error.
- **Doctor:** read-only (no ShotGrid writes, no folders, no plates touched). One line per check, `OK` / `WARN` / `FAIL`:
  - **config:** the Pipeline Configuration and config commit the project really runs (`--expect-config` fails if it is another), and that `shot_plate` is `<Shot>.####.exr`, not the old `p###` layout.
  - **paths:** the plate and review MOV paths of one real Shot (`--shot`, default the newest), resolved by Toolkit.
  - **settings:** the ingest settings from the configuration; the slate `.nk` and vendor logo exist.
  - **preset:** the saved Hiero `SlateX Ingest` preset under `~/.nuke/Processors`: matches the templates, or is stale (the next ingest rebuilds it and logs "rebuilding it from the templates").
  - **slate:** `Nuke -t` renders the self-test MOV in a temporary folder (deleted after; `--keep` keeps it) and must report `netflix slate`; the built-in fallback slate is a failure. No render licence: it retries with `-i`. `--no-slate` skips it.
  - Exit 0: all OK; 2: warnings only; 1: something failed.
- **Re-render MOVs:** `sx-ingest rerender --project storm (--shots A B | --sequence EP_3 | --all) [--changed] [--dry-run]`, or the panel's **Re-render MOVs** button (the highlighted rows, else the ticked ones). The slate of a review MOV is made when the plate is ingested, and re-running a sheet skips a plate that is already there, so a Scope of Work written or changed later never reached the MOV. This builds the MOV job again from ShotGrid and the disk (the newest published plate, the Shot's Scope of Work, Description and status, the Version's own MOV path) and hands it to the same dispatch (local worker or Deadline); the Version's MOV is replaced. No Version, plate, Shot or Cut is written. Slate text from the sheet (Notes, Lens, ...) is kept from the MOV's old job file; a blank scope in ShotGrid never blanks the old one. `--changed` skips shots whose finished MOV already shows the current scope, description and status. A scope edited in the panel is saved by Ingest (Fast), so ingest first, then re-render. See `rerender.py`.
- **Watch folder:** drop `name.csv` / `name.xlsx` and/or `name.edl` (the same name means they go together). After `--settle` seconds without changes they are ingested, then moved with their report to `_done/` (everything ingested) or `_failed/` (something wasn't, or the run crashed: see `error.txt`). Only one watcher can run per folder. `resources/sx-ingest-watch.service` runs it as a systemd service.

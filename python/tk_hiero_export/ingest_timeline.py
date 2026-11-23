# MIT License
#
# Copyright (c) 2026 SlateX
#
# Turns planned plates into what the ingest pipeline understands: one Hiero
# timeline per ShotGrid Sequence (named exactly like the Sequence code) with
# one clip per Shot on it (named exactly like the Shot code, cut to the plate's
# full frame range). Each track item carries the panel's status / task
# template as Hiero tags (ingest_options), which the export preset maps to
# ShotGrid. The existing export preset then does the rest. hiero is only
# imported inside the functions that need it.

import datetime

try:
    from . import ingest_options
except ImportError:  # unit tests load the files directly
    import ingest_options


def group_by_sequence(items):
    """[(sequence code, [items])] in a stable order, items in file order."""
    groups = {}
    for item in items:
        groups.setdefault(item.sequence_code, []).append(item)
    return sorted(groups.items())


def _project():
    import hiero.core

    projects = hiero.core.projects(hiero.core.Project.kUserProjects)
    return projects[-1] if projects else hiero.core.newProject()


def _add_clip_to_track(track, clip, name, position, duration):
    """Put ``clip`` on ``track`` at ``position``; works with both API shapes
    Hiero has (addTrackItem(clip, position) and createTrackItem + setters)."""
    try:
        track_item = track.addTrackItem(clip, position)
    except TypeError:
        track_item = track.createTrackItem(name)
        track_item.setSource(clip)
        track_item.setSourceIn(0)
        track_item.setSourceOut(duration - 1)
        track_item.setTimelineIn(position)
        track_item.setTimelineOut(position + duration - 1)
        track.addTrackItem(track_item)
    track_item.setName(name)
    return track_item


def _tag(track_item, names, text=None):
    """Put a Hiero tag called ``name`` on ``track_item`` for each name; the
    shot-text tag carries the Scope of Work / Description."""
    import hiero.core

    for name in names:
        tag = hiero.core.Tag(name)
        if name == ingest_options.SHOT_TEXT_TAG and text:
            ingest_options.tag_shot_text(tag, text)
        track_item.addTag(tag)


def _read_clip(sequence, log=None):
    """A Hiero Clip with every frame of ``sequence``, whatever separates the
    name from the frame number (name.1001.exr, name_1001.exr). The #### pattern
    is tried first, then %04d, then the first frame; the first form whose
    duration is the whole sequence wins. Returns (clip, duration)."""
    import hiero.core

    wanted = sequence.last - sequence.first + 1
    best, tried = None, []
    for source in sequence.media_sources:
        try:
            clip = hiero.core.Clip(hiero.core.MediaSource(source))
            duration = int(clip.duration())
        except Exception as exc:
            tried.append("%s (%s)" % (source, exc))
            continue
        if duration == wanted:
            return clip, duration
        tried.append("%s (%d of %d frames)" % (source, duration, wanted))
        if best is None or duration > best[1]:
            best = (clip, duration)
    if best is not None and best[1] >= 1:
        if log:
            log("Hiero read %d of %d frames of %s; tried: %s" % (best[1], wanted, sequence.pattern, "; ".join(tried)))
        return best
    raise ValueError("Hiero read no frames from %s; tried: %s" % (sequence.hash_pattern, "; ".join(tried)))


def build_sequences(items, logger=None, in_place=False):
    """
    Build the timelines for ``items`` (ingest_plan.PlanItem, already checked).
    Returns ``(hiero_sequences, failed)`` where ``failed`` is a list of
    ``(item, reason)``. The clips and timelines are kept in the project in a
    bin "Ingest <date time>" so the artist can see what was ingested. With
    ``in_place`` every clip is tagged so the export registers its own EXRs
    instead of copying them.
    """
    import hiero.core

    def log(message):
        if logger is not None:
            logger(message)

    project = _project()
    bin_name = "Ingest %s" % datetime.datetime.now().strftime("%Y-%m-%d %H%M")
    ingest_bin = hiero.core.Bin(bin_name)
    project.clipsBin().addItem(ingest_bin)

    sequences, failed = [], []
    for sequence_code, group in group_by_sequence(items):
        timeline = hiero.core.Sequence(sequence_code)
        track = hiero.core.VideoTrack("Plates")
        timeline.addTrack(track)
        position, placed = 0, 0
        for item in group:
            try:
                clip, duration = _read_clip(item.sequence, log)
                clip.setName(item.shot_code)
                if placed == 0:
                    for setter, getter in (("setFormat", "format"), ("setFramerate", "framerate")):
                        try:
                            getattr(timeline, setter)(getattr(clip, getter)())
                        except Exception as exc:
                            log("Timeline %s: %s skipped (%s)" % (sequence_code, setter, exc))
                track_item = _add_clip_to_track(track, clip, item.shot_code, position, duration)
                try:
                    _tag(track_item, ingest_options.tags_for(item, in_place),
                         ingest_options.shot_text(item))
                except Exception:
                    # an untagged plate would be exported without its status:
                    # take it off the timeline instead
                    track.removeItem(track_item)
                    raise
                ingest_bin.addItem(hiero.core.BinItem(clip))
                position += duration
                placed += 1
            except Exception as exc:
                failed.append((item, str(exc)))
                log("Could not put %s on the timeline: %s" % (item.shot_code, exc))
        if placed:
            ingest_bin.addItem(hiero.core.BinItem(timeline))
            sequences.append(timeline)
            log("Timeline %s: %d shot(s)" % (sequence_code, placed))
    return sequences, failed

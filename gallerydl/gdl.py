# Batch URL Importer — an Atelier Studio plugin
# Copyright (C) 2026 Tejeswaar
#
# This program is free software; you can redistribute it and/or modify
# it under the terms of the GNU General Public License version 2 as
# published by the Free Software Foundation.
#
# It links against gallery-dl (GPL-2.0) and is therefore GPL-2.0 too.
# Distributed WITHOUT ANY WARRANTY; see the LICENSE file for details.

"""The ONLY module in the app that imports gallery-dl.

gallery-dl has no documented Python API — "document how to use as a
library" is still open upstream, and what works today is internals that
a minor release may move. So every import of it is quarantined here:
when upstream changes, this is the one file to fix.

Two things were verified by probe against 1.32.9 rather than assumed,
because guessing at an undocumented API is how you ship a bug:

  * DataJob enumerates a gallery WITHOUT downloading a byte, so we can
    count items up front and show an honest bar from item one.
  * job.out is the real progress contract (upstream ships three
    implementations of it: NullOutput, PipeOutput, TerminalOutput) and
    it reports BYTES, not just files.

The `hooks` mechanism looked like the obvious choice and is a trap:
DownloadJob.hooks is a plain `()` until postprocessors are configured,
so registering a callback needs a private-attribute hack, and an
exception raised inside a hook is swallowed. `out` needs neither.
"""
import io
import re
from pathlib import Path

VERSION = "1.32.9"          # the version this adapter was written for

# Message.Url — a downloadable item — and Message.Queue, a link to another
# gallery. Numeric because gallery_dl.message is itself internal; the
# values have not moved for the life of the project.
_MSG_URL = 3
_MSG_QUEUE = 6

#: gallery-dl's own prefix for "hand this link to yt-dlp"
_YTDL = "ytdl:"


def installed_version() -> str:
    from gallery_dl import version
    return version.__version__


def resolve(url: str) -> str:
    """The link as gallery-dl must be given it.

    gallery-dl reads galleries and has no reader for YouTube, Vimeo and
    the other video sites: their links raised NoExtractorError, a bare
    traceback. It will hand a link to yt-dlp, but only when the link says
    so ("ytdl:…"), so one that gallery-dl cannot read and yt-dlp can is
    prefixed here. Neither: a ValueError with the sentence to show."""
    from gallery_dl import extractor

    if url.startswith(_YTDL) or extractor.find(url) is not None:
        return url
    try:
        from yt_dlp.extractor import gen_extractor_classes
    except ImportError:
        gen_extractor_classes = tuple
    for reader in gen_extractor_classes():
        if reader.ie_key() != "Generic" and reader.suitable(url):
            return _YTDL + url
    raise ValueError(
        "That link is not from a site this can read. Check that it is the "
        "gallery's or playlist's own page.")


def is_video_site(url: str) -> bool:
    """Whether `resolve` sent this link to yt-dlp."""
    return url.startswith(_YTDL)


def read_carousel_videos() -> None:
    """Make a Pinterest carousel give its videos.

    gallery-dl 1.32.9 takes every carousel slide's PICTURE, which for a
    video slide is only its cover: a pin of 14 videos came back as 14
    JPGs (measured 2026-12-13). A slide with a video is read here the way
    gallery-dl reads a video pin. Leaves gallery-dl alone if an upgrade
    moved what this relies on."""
    from gallery_dl.extractor import pinterest

    base = pinterest.PinterestExtractor
    theirs = getattr(base, "_extract_carousel", None)
    if (theirs is None or not hasattr(base, "_extract_video")
            or getattr(theirs, "reads_videos", False)):
        return

    def _extract_carousel(self, pin, carousel_data):
        files = []
        for slot in carousel_data["carousel_slots"]:
            listed = (slot.get("videos") or {}).get("video_list")
            if listed and self.videos:
                media = self._extract_video(slot["videos"])
                media["media_id"] = slot.get("id") or ""
                files.append(media)
            else:
                files += theirs(self, pin, {"carousel_slots": [slot]})
        return files

    _extract_carousel.reads_videos = True
    base._extract_carousel = _extract_carousel


def folder_name(url: str) -> str:
    """A readable, Windows-safe folder name derived from the URL.

    'https://www.pixiv.net/users/12345' -> 'pixiv.net_users_12345'
    """
    # scheme first, THEN trailing slashes — the other order turns a bare
    # "https://" into a folder literally named "https"
    url = url.strip().removeprefix(_YTDL)
    stripped = re.sub(r"^https?://(www\.)?", "", url.strip()).rstrip("/")
    safe = re.sub(r'[<>:"/\\|?*]+', "_", stripped)
    safe = re.sub(r"_{2,}", "_", safe).strip("._ ")
    return (safe[:80] or "import")


#: What a video's thumbnail can be saved as — yt-dlp's
#: FFmpegThumbnailsConvertor writes these.
THUMBNAIL_FORMATS = ("jpg", "png", "webp")


def ytdl_options(ffmpeg_dir: str = "", thumbnails: str = "") -> dict:
    """The options handed to yt-dlp for every video in a gallery.

    `thumbnails` is a format from THUMBNAIL_FORMATS, or "" for none. yt-dlp
    writes the site's thumbnail next to the video under the video's own
    name ("clip.mp4" and "clip.jpg") and converts it before the video
    downloads. gallery-dl has no thumbnail setting of its own; its yt-dlp
    downloader passes these through ("raw-options")."""
    opts: dict = {}
    if ffmpeg_dir:
        opts["ffmpeg_location"] = ffmpeg_dir
    if thumbnails in THUMBNAIL_FORMATS:
        opts["writethumbnail"] = True
        opts["postprocessors"] = [{"key": "FFmpegThumbnailsConvertor",
                                   "format": thumbnails,
                                   "when": "before_dl"}]
    return opts


def configure(dest: Path, *, limit: int = 0, include_video: bool = True,
              browser_cookies: str = "", ffmpeg_dir: str = "",
              thumbnails: str = "", video_site: dict | None = None
              ) -> None:
    """Point gallery-dl at our folder and our settings, not the user's.

    gallery-dl normally reads ~/gallery-dl.conf. We load it (a power
    user may have site credentials in there) and then override the
    things that are ours to decide: where files go, and that nothing
    is written to a terminal we do not have.

    `video_site`: yt-dlp options for a link handed to it whole (a YouTube
    playlist) — the JavaScript runtime YouTube's links need.
    """
    from gallery_dl import config

    config.clear()
    config.load()                                   # user's own config, if any
    config.set((), "base-directory", str(dest))
    config.set((), "directory", [])                 # flat: no site subfolders
    config.set(("output",), "mode", "null")         # we are not a terminal
    config.set(("output",), "progress", False)

    # byte-level progress after 1s of a slow file instead of the 3s
    # default — this is what keeps a single large video from looking
    # frozen, the exact failure the yt-dlp importer had to patch around
    config.set(("downloader",), "progress", 1.0)

    if limit > 0:
        config.set(("extractor",), "image-range", f"1-{limit}")

    if include_video:
        config.set(("downloader", "ytdl"), "module", "yt_dlp")
        raw = ytdl_options(ffmpeg_dir, thumbnails)
        if raw:
            # BOTH homes: a gallery's video goes through the yt-dlp
            # DOWNLOADER, but a link gallery-dl hands wholly to yt-dlp
            # (its `ytdl` extractor) builds its own yt-dlp from the
            # EXTRACTOR's options and never reads the downloader's —
            # measured: ffmpeg "not installed" with only one set.
            config.set(("downloader", "ytdl"), "raw-options", raw)
        config.set(("extractor", "ytdl"), "raw-options", {
            **raw,
            # the largest picture still wins; among equals an MP4, since
            # editors refuse the MKV and WebM YouTube would otherwise give
            "format_sort": ["res", "fps", "ext:mp4:m4a"],
            # one private video in a playlist must not stop the rest
            "ignoreerrors": True,
            **(video_site or {})})
        read_carousel_videos()
    else:
        config.set(("extractor",), "videos", False)

    # Sites needing a login use the browser session the user already
    # has. Atelier never asks for, stores, or transmits a site password
    # — gallery-dl supports raw credentials in a config file and we
    # deliberately do not expose that.
    if browser_cookies:
        config.set(("extractor",), "cookies", [browser_cookies])


def count_items(url: str, limit: int = 0) -> int | None:
    """How many files this URL yields, without downloading any of them.

    Returns None if the gallery could not be enumerated (private, gone,
    or an extractor that will not simulate) — the caller then shows an
    honest indeterminate status instead of a made-up total.

    A link that only POINTS at one gallery (pin.it/…, a share link) is
    followed: counted as it stood it held 0 files, and a pin of 14 was
    refused as "nothing to download". A link that points at MANY (a
    person's boards) would have to be read whole to be counted, so its
    total is unknown, never 0.
    """
    if is_video_site(url):
        return _count_videos(url, limit)
    from gallery_dl import job

    try:
        for _ in range(4):                  # a pointer to a pointer, at most
            probe = job.DataJob(url, file=io.StringIO())
            probe.run()
            if probe.exception is not None:
                return None
            files = sum(1 for entry in probe.data if entry[0] == _MSG_URL)
            onward = [entry[1] for entry in probe.data
                      if entry[0] == _MSG_QUEUE]
            if not onward:
                return files
            if files or len(onward) > 1:
                return None
            url = onward[0]
        return None
    except Exception:
        return None


def _count_videos(url: str, limit: int = 0) -> int | None:
    """A playlist's length from its LIST, one page rather than a page per
    video: opening each of 100 YouTube videos to count them would take
    ten minutes. Private and deleted ones are listed but never arrive."""
    from yt_dlp import YoutubeDL

    try:
        with YoutubeDL({"extract_flat": "in_playlist", "quiet": True,
                        "no_warnings": True, "skip_download": True,
                        "playlistend": limit or None}) as ydl:
            info = ydl.extract_info(url.removeprefix(_YTDL), download=False)
        if "entries" not in info:
            return 1
        entries = [e for e in info["entries"] if e]
        if any(e.get("_type") == "playlist"
               or str(e.get("ie_key") or "").endswith("Tab")
               for e in entries):
            return None         # a channel's tabs: lists inside the list
        return sum(1 for e in entries if e.get("title") not in (
            "[Private video]", "[Deleted video]"))
    except Exception:
        return None


class Reporter:
    """Receives gallery-dl's progress. Implements the same four methods
    as upstream's own output classes."""

    def start(self, path: str) -> None: ...
    def success(self, path: str) -> None: ...
    def skip(self, path: str) -> None: ...
    def progress(self, bytes_total, bytes_downloaded,
                 bytes_per_second) -> None: ...


def download(url: str, reporter: Reporter) -> int:
    """Run the download. Returns gallery-dl's exit status (0 = success).

    Cancellation is not cooperative here and does not need to be: the
    scheduler kills the whole worker process tree.
    """
    from gallery_dl import job

    dl = job.DownloadJob(url)
    dl.out = reporter
    return dl.run()


def unsupported_url_error() -> type[Exception]:
    from gallery_dl import exception
    return exception.NoExtractorError

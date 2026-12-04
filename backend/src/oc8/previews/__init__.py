"""Previews oc8 renders itself, from stored file bytes, for the person who
approves an upload (`oc8.previews.render`, `oc8.previews.card`)."""

from oc8.previews.render import MAX_PREVIEW_PAGES, PreviewResult, render_previews

__all__ = ["MAX_PREVIEW_PAGES", "PreviewResult", "render_previews"]

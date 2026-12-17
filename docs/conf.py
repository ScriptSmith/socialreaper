"""Sphinx configuration for the socialreaper documentation."""

from importlib import metadata

project = "socialreaper"
author = "Adam Smith"
copyright = "2017 to 2026, Adam Smith"
release = metadata.version("socialreaper")
version = ".".join(release.split(".")[:2])

extensions = [
    "myst_parser",
    "sphinx.ext.autodoc",
    "sphinx.ext.intersphinx",
    "sphinx.ext.viewcode",
]

source_suffix = {".md": "markdown"}
exclude_patterns = ["_build"]
nitpicky = False

autodoc_member_order = "bysource"
autodoc_typehints = "description"
autodoc_class_signature = "separated"
autodoc_default_options = {"show-inheritance": True}

intersphinx_mapping = {"python": ("https://docs.python.org/3", None)}

myst_heading_anchors = 3

html_theme = "furo"
html_title = f"socialreaper {release}"

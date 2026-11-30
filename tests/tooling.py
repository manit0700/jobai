"""Marker for tests that build or read a real resume PDF. They need tectonic and poppler (pdftotext, pdfinfo) and skip without them;
CI installs both on Linux and macOS, and neither on Windows."""
import shutil

import pytest

HAVE_RESUME_TOOLS = all(shutil.which(t) for t in ("tectonic", "pdftotext", "pdfinfo"))
needs_resume_tools = pytest.mark.skipif(not HAVE_RESUME_TOOLS, reason="needs tectonic and poppler (pdftotext, pdfinfo)")

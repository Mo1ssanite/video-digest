# -*- coding: utf-8 -*-
"""Shared offline test harness & imports for video-digest test suites."""
import contextlib
import email.message
import gzip
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import numpy as np
from PIL import Image

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import bili_common as bc  # noqa: E402
import bili_login as bl  # noqa: E402
import douyin_common as dc  # noqa: E402
import media_source as ms  # noqa: E402
import video_digest as vd  # noqa: E402
import video_scene_frames as vsf  # noqa: E402


class VideoDigestTestBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="vd_unit_")
        self.out_dir = Path(self.tmp) / "out"
        self.out_dir.mkdir(parents=True, exist_ok=True)
        self._orig_env = dict(os.environ)
        self._orig_vsf_cookie = vsf._COOKIE
        vsf._COOKIE = ""

    def tearDown(self):
        vsf._COOKIE = self._orig_vsf_cookie
        os.environ.clear()
        os.environ.update(self._orig_env)
        shutil.rmtree(self.tmp, ignore_errors=True)

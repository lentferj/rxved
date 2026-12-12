# SPDX-License-Identifier: GPL-2.0-or-later
# SPDX-FileCopyrightText: Copyright (C) 2026  rxved contributors
#
# This file is part of rxved.
#
# rxved is free software: you can redistribute it and/or modify it under the
# terms of the GNU General Public License as published by the Free Software
# Foundation, either version 2 of the License, or (at your option) any later
# version.
#
# rxved is distributed in the hope that it will be useful, but WITHOUT ANY
# WARRANTY; without even the implied warranty of MERCHANTABILITY or FITNESS
# FOR A PARTICULAR PURPOSE. See the GNU General Public License for more
# details.

"""Where rxved's sysex library lives, and what it holds.

No schema, no SQL and no duplicate rules belong here: those are the
shared :mod:`vinsynlib.syxdb` store's. This module supplies the
application name, the codec, and the one conventional path beside
the favourites database.
"""

from __future__ import annotations

import os

from rxved.favorites import APP_NAME
from vinsynlib import syxdb

from xv.codec import XvCodec

__all__ = [
    "APP_NAME",
    "CODEC",
    "bind",
    "default_path",
    "store",
]

CODEC = XvCodec()

_BOUND = syxdb.bind(APP_NAME, CODEC)


def bind() -> syxdb.Bound:
    """This application's binding of the shared library."""
    return _BOUND


def default_path() -> str:
    """The library beside the *default* favourites database."""
    return _BOUND.default_path()


def _checked_path(path: str | os.PathLike[str] | None) -> str:
    """A path to open, refusing the spellings that mean "not this file".

    ``None`` means the conventional location on purpose. A bytes path
    is refused because ``os.fspath`` on one would produce a path this
    module would otherwise pass to SQLite, and an empty string is
    refused rather than silently becoming the default: a caller that
    resolved a path to nothing should hear about it.
    """
    if path is None:
        return default_path()
    if isinstance(path, bytes):
        raise ValueError("a library path is text, not bytes")
    text = os.fspath(path)
    if not isinstance(text, str):
        raise ValueError("a library path is text")
    if not text:
        raise ValueError("a library path is empty")
    return text


def store(path: str | os.PathLike[str] | None = None) -> syxdb.SyxLibrary:
    """Open (or create) this application's library at ``path`` or the default.

    ``":memory:"`` is preserved as the one throwaway store. The
    caller owns the returned store and must close it.
    """
    return syxdb.SyxLibrary(_checked_path(path), codec=CODEC)

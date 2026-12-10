#!/usr/bin/env python
# -----------------------------------------------------------------------------
# Copyright (c) 2026, Argonne National Laboratory.
#
# Distributed under the terms of an Open Source License.
#
# The full license is in the file LICENSE.pdf, distributed with this software.
# -----------------------------------------------------------------------------

import argparse
import shutil
import sys
from pathlib import Path

from nexusformat.nexus import NeXusError

from nxrefine.nxcatalog import CATALOG_FILE, NXCatalog
from nxrefine.nxsettings import NXSettings

SUCCESS = 0
FAILED = 1


class ProgressBar:
    """Show the progress of reading files as '#'s on a single line.

    The bar is only drawn if output is to a terminal, as in the progress
    bars of the workflow scripts.

    Parameters
    ----------
    enabled : bool
        False if no progress is to be shown.
    """

    def __init__(self, enabled=True):
        self.enabled = enabled and sys.stdout.isatty()
        self.drawn = False

    def update(self, value, total, message=''):
        """Draw the bar after `value` of `total` files have been read."""
        if not self.enabled:
            return
        n = len(str(total))
        width = min(40, max(10, shutil.get_terminal_size().columns - 2*n - 8))
        filled = int(width * value / max(total, 1))
        bar = '#' * filled + '.' * (width - filled)
        print(f"\r[{bar}] {value:{n}d} / {total}", end='', flush=True)
        self.drawn = True

    def finish(self):
        """End the line of the bar, if it was drawn."""
        if self.drawn:
            print('')
            self.drawn = False


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Create or update the catalog of experiments, parents "
                    "and scans, and add or remove its root directories. The "
                    "catalog is updated after the root directories are "
                    "changed unless --no-update is given. Files that have "
                    "not changed are not reread. The exit code is 0 on "
                    "success and 1 if a root directory could not be added, "
                    "a root directory could not be reached or the update "
                    "failed.")
    parser.add_argument('-a', '--add-root', action='append', default=[],
                        metavar='DIRECTORY',
                        help='add a root directory, whose subdirectories '
                             'are experiments, creating the catalog if '
                             'necessary (may be repeated)')
    parser.add_argument('-r', '--remove-root', action='append', default=[],
                        metavar='DIRECTORY',
                        help='remove a root directory and everything '
                             'catalogued below it (may be repeated)')
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument('-u', '--update', action='store_true',
                      help='update the catalog, which is the default, even '
                           'if the root directories are not changed')
    mode.add_argument('-l', '--list', action='store_true',
                      help='list the root directories and the contents of '
                           'the catalog without updating it')
    mode.add_argument('-n', '--no-update', action='store_true',
                      help='only change the root directories')
    parser.add_argument('--rebuild', action='store_true',
                        help='rebuild the catalog from scratch instead of '
                             'updating it')
    parser.add_argument('-D', '--database', default=None,
                        help='catalog file (default: nxcatalog.db in the '
                             'server directory)')
    parser.add_argument('-q', '--quiet', action='store_true',
                        help='do not print progress or a summary')

    args = parser.parse_args(argv)

    def report(message):
        if not args.quiet:
            print(message)

    try:
        database = (Path(args.database) if args.database
                    else NXSettings().directory / CATALOG_FILE)
        catalog = NXCatalog(database)
    except Exception as error:
        print(f"Cannot open the catalog: {error}", file=sys.stderr)
        return FAILED
    report(f"Catalog: {catalog.database}")

    status = SUCCESS
    roots = catalog.roots
    for directory in args.remove_root:
        if Path(directory).resolve() in roots:
            catalog.remove_root(directory)
            report(f"Removed root '{Path(directory).resolve()}'")
        else:
            report(f"'{directory}' is not a root directory of the catalog")
    for directory in args.add_root:
        try:
            catalog.add_root(directory)
            report(f"Added root '{Path(directory).resolve()}'")
        except NeXusError as error:
            print(error, file=sys.stderr)
            status = FAILED

    if args.list:
        list_catalog(catalog)
        return status
    if args.no_update:
        return status

    if not catalog.roots:
        print("No root directories have been defined; use --add-root",
              file=sys.stderr)
        return FAILED

    progress = ProgressBar(enabled=not args.quiet)
    try:
        counts = catalog.scan_tree(update=not args.rebuild,
                                   progress=progress.update)
    except NeXusError as error:
        progress.finish()
        print(error, file=sys.stderr)
        return FAILED
    progress.finish()
    summarize(counts, report)
    if counts['missing']:
        status = FAILED
    return status


def list_catalog(catalog):
    """Print the root directories and the contents of the catalog."""
    print("Root directories:")
    for root in catalog.roots:
        print(f"  {root}")
    print(f"{len(catalog.get_experiments())} experiments, "
          f"{len(catalog.get_parents())} parents, "
          f"{len(catalog.get_scans())} scans")


def summarize(counts, report):
    """Report the result of updating the catalog."""
    message = (f"{counts['experiments']} experiments: {counts['read']} files "
               f"read, {counts['unchanged']} unchanged")
    if counts['failed']:
        message += f", {counts['failed']} unreadable"
    if counts['denied']:
        message += f", {len(counts['denied'])} folders cannot be read"
    if counts['stopped']:
        message += " (cancelled)"
    report(message)
    if counts['missing']:
        print("Not reachable: " + ', '.join(counts['missing']),
              file=sys.stderr)


if __name__ == "__main__":
    sys.exit(main())

import itertools
import plistlib
import re
import shlex
import tarfile

import zstandard

import xbstrap.subpkgs as _subpkgs
import xbstrap.util as _util
from xbstrap.exceptions import GenericError


def read_repodata(path):
    with open(path, "rb") as zidx:
        dctx = zstandard.ZstdDecompressor()
        with dctx.stream_reader(zidx) as reader:
            with tarfile.open(fileobj=reader, mode="r|") as tar:
                for ent in tar:
                    if ent.name != "index.plist":
                        continue
                    with tar.extractfile(ent) as idxpl:
                        pkg_idx = plistlib.load(idxpl, fmt=plistlib.FMT_XML)
                        return pkg_idx


class XbpsVersion:
    def __init__(self, comps, revision=1):
        self.comps = comps
        self.revision = revision


# This matches the version parsing algorithm in xbps.
def parse_components(v):
    modifiers = {
        "alpha": -3,
        "beta": -2,
        "pre": -1,
        "rc": -1,
        "pl": 0,
        ".": 0,
    }
    alphas = "abcdefghijklmnopqrstuvwxyz"

    n = 0
    out = []

    def consume_next_token():
        nonlocal n

        # Integers correspond to a single component.
        if v[n].isdigit():
            d = 0
            while n < len(v) and v[n].isdigit():
                d = (d * 10) + int(v[n])
                n += 1
            out.append(d)
            return

        # Modifiers correspond to a single component with a fixed value.
        for modifier, prio in modifiers.items():
            if v[n:].startswith(modifier):
                out.append(prio)
                n += len(modifier)
                return

        # Letters correspond to two components: (0, idx + 1).
        # For example: versions "0.2" and "0b" are identical.
        idx = alphas.find(v[n].lower())
        if idx >= 0:
            out.append(0)
            out.append(idx + 1)

        # Consume the character. It does _not_ contribute to the version.
        n += 1

    while n < len(v):
        consume_next_token()

    return out


def parse_version(v, *, strip_pkgname=True):
    if strip_pkgname:
        v = v.split("-")[-1]

    # Split into components + revision.
    # Technically, xbps's parsing code allows the revision to appear in the middle of a version.
    # We only accept revision at the end of a version string.
    parts = v.split("_")
    comps = parse_components(parts[0])
    if len(parts) > 1:
        if len(parts) != 2:
            raise RuntimeError("Expected at most one revision in xbps version")
        revision = int(parts[1])
    else:
        revision = 1

    return XbpsVersion(comps, revision)


def compare_version(v1, v2):
    for c1, c2 in itertools.zip_longest(v1.comps, v2.comps, fillvalue=0):
        if c1 != c2:
            return c1 - c2
    if v1.revision != v2.revision:
        return v1.revision - v2.revision
    return 0


# XBPS INSTALL/REMOVE scripts are called with arguments:
# <action> <pkgname> <version> <update yes/no> "no" <arch>


def _compose_xbps_script(pkg, phases):
    # Subpackages only get their own scripts, not the ones of the main package.
    pkg_yml = pkg._this_yml if pkg.is_main_pkg else pkg._subpkg_yml
    scripts = pkg_yml.get("scripts", dict())
    step_sh = []
    for phase, key in phases:
        phase_steps = []
        for step_yml in scripts.get(key, []):
            args_yml = step_yml["args"]
            if isinstance(args_yml, str):
                step = "(eval " + shlex.quote(args_yml) + ")"
            else:
                step = (
                    "(exec `which "
                    + shlex.quote(args_yml[0])
                    + "`"
                    + "".join(" " + shlex.quote(q) for q in args_yml[1:])
                    + ")"
                )
            if not step_yml.get("on_update", True):
                step = '[ "$4" = yes ] || ' + step
            phase_steps.append(step)
        if phase_steps:
            step_sh.append(
                phase
                + ")\n"
                + "".join(f"    {step} || exit\n" for step in phase_steps)
                + "    ;;\n"
            )

    if not step_sh:
        return None
    return '#!/bin/sh\ncase "$1" in\n' + "".join(step_sh) + "esac\n"


def compose_xbps_install(cfg, pkg):
    return _compose_xbps_script(pkg, [("pre", "pre_install"), ("post", "post_install")])


def compose_xbps_remove(cfg, pkg):
    return _compose_xbps_script(
        pkg, [("pre", "pre_remove"), ("post", "post_remove"), ("purge", "purge")]
    )


# Resolves file patterns against the files claimed by the package. Returns (path, hits) for each
# file that matches, where hits are the indices of the matching patterns.
def match_file_patterns(pkg, key, patterns, mapping):
    regexes = [
        re.compile(_util.translate_glob(pat, recursive=True, include_hidden=True))
        for pat in patterns
    ]
    # Also track matches in other subpackages to only reject patterns that match nothing at all.
    matched = [False] * len(patterns)
    files = []
    for path, child in _subpkgs.walk_files(mapping):
        hits = [idx for idx, regex in enumerate(regexes) if regex.match(path)]
        if not hits:
            continue
        for idx in hits:
            matched[idx] = True
        if pkg.name not in child.claims:
            continue
        files.append((path, hits))

    for pat, m in zip(patterns, matched):
        if not m:
            raise GenericError(f"Pattern {pat} in {key} of {pkg.name} does not match any file")
    return files


# Resolves the file patterns in the package's yml key against the files claimed by the package.
def compose_xbps_file_list(pkg, key, mapping):
    patterns = pkg._this_yml.get(key, [])
    if not patterns:
        return None

    files = [path for path, _ in match_file_patterns(pkg, key, patterns, mapping)]
    for path in files:
        if any(c.isspace() for c in path):
            raise GenericError(f"File {path} in {key} of {pkg.name} contains whitespace")
    if not files:
        return None
    return " ".join(sorted(files))


# Resolves file_attrs against the files claimed by the package. Returns (path, uid, gid, mode) for
# each file, where a mode of None keeps the mode that the file has in the staging directory.
def compose_xbps_file_attrs(pkg, mapping):
    attrs_yml = pkg._this_yml.get("file_attrs", [])
    patterns = []
    pattern_attrs = []
    for idx, attr_yml in enumerate(attrs_yml):
        for pat in attr_yml["include"]:
            patterns.append(pat)
            pattern_attrs.append(idx)

    attrs = []
    for path, hits in match_file_patterns(pkg, "file_attrs", patterns, mapping):
        matching = {pattern_attrs[idx] for idx in hits}
        if len(matching) > 1:
            raise GenericError(f"File {path} matches multiple file_attrs of {pkg.name}")
        attr_yml = attrs_yml[matching.pop()]
        mode = int(attr_yml["mode"], 8) if "mode" in attr_yml else None
        attrs.append((path, attr_yml.get("uid", 0), attr_yml.get("gid", 0), mode))
    return attrs

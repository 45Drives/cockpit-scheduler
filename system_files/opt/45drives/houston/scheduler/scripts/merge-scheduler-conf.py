#!/usr/bin/env python3
"""
Package-upgrade helper: carry the administrator's scheduler.conf values
across a package upgrade.

scheduler.conf lives under /opt, so dpkg and rpm replace it with the packaged
defaults on every upgrade. The package's pre-install hook copies the existing
file aside; this script then applies every option from that copy onto the
newly installed file. Comments and options added by the new package are kept.

Usage:
    python3 merge-scheduler-conf.py BACKUP [CONF]
"""
import configparser
import os
import re
import sys

CONF_PATH = "/opt/45drives/houston/scheduler/scheduler.conf"

SECTION_RE = re.compile(r"^\s*\[([^\]]+)\]\s*$")
OPTION_RE = re.compile(r"^(\s*)([^#;\s\[][^=:]*?)(\s*[=:]\s*)(.*?)\s*$")


def parse_options(text):
    """Return ``{section: [(key, value), ...]}`` in file order."""
    parser = configparser.ConfigParser(interpolation=None)
    parser.optionxform = str
    parser.read_string(text)

    sections = {}
    for section in parser.sections():
        sections[section] = list(parser._sections[section].items())
    if parser.defaults():
        sections["DEFAULT"] = list(parser.defaults().items())
    return sections


def format_option(key, value):
    """Indent continuation lines so ConfigParser reads them as one value."""
    return "{} = {}".format(key, value.replace("\n", "\n    "))


def merge(new_text, old_text):
    """Apply ``old_text`` option values onto ``new_text``, keeping its layout."""
    old = parse_options(old_text)
    old_lookup = {
        section: {key.lower(): (key, value) for key, value in options}
        for section, options in old.items()
    }
    applied = set()
    out = []
    current = None

    def append_missing(section):
        missing = [
            (key, value)
            for key, value in old.get(section, [])
            if (section, key.lower()) not in applied
        ]
        if not missing:
            return
        while out and not out[-1].strip():
            out.pop()
        for key, value in missing:
            out.append(format_option(key, value))
            applied.add((section, key.lower()))
        out.append("")

    for line in new_text.splitlines():
        match = SECTION_RE.match(line)
        if match:
            if current is not None:
                append_missing(current)
            current = match.group(1).strip()
            out.append(line)
            continue
        match = OPTION_RE.match(line)
        if match and current is not None:
            key = match.group(2).strip().lower()
            previous = old_lookup.get(current, {}).get(key)
            if previous is not None:
                line = (
                    match.group(1)
                    + match.group(2)
                    + match.group(3)
                    + previous[1].replace("\n", "\n    ")
                )
                applied.add((current, key))
        out.append(line)
    if current is not None:
        append_missing(current)

    for section, options in old.items():
        if all((section, key.lower()) in applied for key, _ in options):
            continue
        if out and out[-1].strip():
            out.append("")
        out.append("[{}]".format(section))
        append_missing(section)

    while out and not out[-1].strip():
        out.pop()
    return "\n".join(out) + "\n"


def is_valid(text):
    parser = configparser.ConfigParser(interpolation=None)
    try:
        parser.read_string(text)
    except configparser.Error:
        return False
    return True


def main(argv):
    if len(argv) not in (2, 3):
        sys.stderr.write(__doc__)
        return 2
    backup = argv[1]
    conf = argv[2] if len(argv) == 3 else CONF_PATH
    if not os.path.isfile(backup):
        return 0

    with open(backup) as f:
        old_text = f.read()
    if not is_valid(old_text):
        sys.stderr.write(
            "scheduler.conf: previous settings are not valid INI; "
            "kept packaged defaults and left them in {}\n".format(backup)
        )
        return 1

    new_text = ""
    if os.path.isfile(conf):
        with open(conf) as f:
            new_text = f.read()
    merged = merge(new_text, old_text)
    if not is_valid(merged):
        sys.stderr.write(
            "scheduler.conf: merge produced invalid INI; "
            "kept packaged defaults and left previous settings in {}\n".format(backup)
        )
        return 1

    tmp = conf + ".merge-tmp"
    with open(tmp, "w") as f:
        f.write(merged)
    os.chmod(tmp, 0o644)
    os.rename(tmp, conf)
    os.remove(backup)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))

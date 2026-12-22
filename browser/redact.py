"""What the logs say about files. Users post them in public, and a path holds
at least the name of their account."""

from pathlib import Path
import re

# How a path begins: a file URL, a Windows drive, share or folder, a POSIX
# root, a home folder.
START = r"(?:file:[\\/]*|[A-Za-z]:[\\/]|\\+[\w?.]|/(?=[^\s/])|~[\w.-]*[\\/])"
# In quotes a path ends where they do, not at an apostrophe inside a name.
QUOTED = re.compile(r"""(['"`])(?=%s).*?\1(?!\w)""" % START, re.IGNORECASE)
# Without them its names may hold spaces: it goes on to the ": " before a
# reason, or to the end of the line. Losing words there is the safe mistake.
BARE = re.compile(r"""(?<![\w/\\<])%s[^\r\n"<>|]*?(?=: |:?$|[\r\n"<>|])""" % START, re.IGNORECASE | re.MULTILINE)
URL = re.compile(r"\b(?!file:)[a-z][a-z0-9+.-]+://\S*", re.IGNORECASE)


def without_paths(text):
    """`text` with each path as <path>, each other address as <url> and the
    name of the user's account as <user>."""
    text = BARE.sub("<path>", QUOTED.sub("<path>", URL.sub("<url>", text)))
    try:
        name = Path.home().name
    except RuntimeError:
        return text
    if len(name) > 2:
        text = re.sub(r"(?<!\w)%s(?!\w)" % re.escape(name), "<user>", text, flags=re.IGNORECASE)
    return text


def redacted(value):
    """The same for every text inside an event."""
    if isinstance(value, str):
        return without_paths(value)
    if isinstance(value, dict):
        return {key: redacted(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [redacted(item) for item in value]
    return value

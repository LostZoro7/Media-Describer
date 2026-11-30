"""
Tiny, safe template engine for the description formats.

A format is plain text containing {placeholders}. Each site script says which
placeholders it can fill in. Rendering is a single pass of text replacement, so
a template can never run code, and braces inside the filled-in values (for
example inside MediaInfo text) are never treated as placeholders.
"""
import re

_TOKEN = re.compile(r"\{([A-Za-z_][A-Za-z0-9_]*)\}")


def render(template, values, collapse=False):
    """Replace every known {name} with its value; unknown ones are left as written.

    collapse=True squeezes 3+ line breaks to one blank line and trims the ends
    (used by formats whose optional sections may be empty).
    """
    def fill(match):
        name = match.group(1)
        return str(values[name]) if name in values else match.group(0)

    out = _TOKEN.sub(fill, template)
    if collapse:
        out = re.sub(r"\n{3,}", "\n\n", out).strip()
    return out


def find_tokens(template):
    """Placeholder names used in a template, in order, without duplicates."""
    return list(dict.fromkeys(_TOKEN.findall(template)))


def unknown_tokens(template, known):
    known = set(known)
    return [t for t in find_tokens(template) if t not in known]

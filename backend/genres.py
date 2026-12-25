"""The genres of films and series in Matinee's language, from the table the page has too (web/genres.js)."""
import json
import unicodedata

from . import core

_text = (core.WEB / "genres.js").read_text(encoding="utf-8")
_start = _text.index("const GENRES = ") + len("const GENRES = ")
GENRES = json.loads(_text[_start:_text.index("\n};", _start) + 2])


def genre_fold(name):
    """A name as it is compared (genreFold in web/genres.js): without capitals, accents, spaces and signs."""
    return "".join(c for c in unicodedata.normalize("NFKD", str(name)).lower() if c.isalnum())


GENRE_KEYS = {genre_fold(name): key for key, names in GENRES.items()
              for name in (key, *(n for lang, n in names.items() if lang != "also"), *names.get("also", ()))}


def genre_key(name):
    """A genre's one name in the table, None for one not in it."""
    return GENRE_KEYS.get(genre_fold(name))


def genre_name(name):
    """A genre in Matinee's language, one not known as it is."""
    key = genre_key(name)
    return GENRES[key][core.LANG] if key else name


def genre_names(names):
    """A title's genres in Matinee's language, one it has under two names once."""
    return list(dict.fromkeys(map(genre_name, names or [])))

"""The genres of films and series (web/genres.js): in Matinee's language wherever they are shown, one that the library has
under several names ("Comedy", "Komödie") as one."""
import json
import unittest
from pathlib import Path

from helpers import Backend
from mockjf import MockJellyfin
from test_deploy import load_server
from test_ui import HAVE_CHROMIUM, UiBase

LANGS = ("en", "de", "fr", "es", "nl")
# as TMDB names them for films and for series (its genre lists in each language)
TMDB = {
    "en": "Action|Adventure|Animation|Comedy|Crime|Documentary|Drama|Family|Fantasy|History|Horror|Music|Mystery|Romance"
          "|Science Fiction|TV Movie|Thriller|War|Western",
    "de": "Action|Abenteuer|Animation|Komödie|Krimi|Dokumentarfilm|Drama|Familie|Fantasy|Historie|Horror|Musik|Mystery"
          "|Liebesfilm|Science Fiction|TV-Film|Thriller|Kriegsfilm|Western",
    "fr": "Action|Aventure|Animation|Comédie|Crime|Documentaire|Drame|Familial|Fantastique|Histoire|Horreur|Musique|Mystère"
          "|Romance|Science-Fiction|Téléfilm|Thriller|Guerre|Western",
    "es": "Acción|Aventura|Animación|Comedia|Crimen|Documental|Drama|Familia|Fantasía|Historia|Terror|Música|Misterio"
          "|Romance|Ciencia ficción|Película de TV|Suspense|Bélica|Western",
    "nl": "Actie|Avontuur|Animatie|Komedie|Misdaad|Documentaire|Drama|Familie|Fantasie|Historisch|Horror|Muziek|Mysterie"
          "|Romantiek|Sciencefiction|TV Film|Thriller|Oorlog|Western",
}
SERIES = ["Action & Adventure", "Kids", "News", "Reality", "Sci-Fi & Fantasy", "Soap", "Talk", "War & Politics"]


class GenreTableTest(unittest.TestCase):
    """The table itself, as the backend reads it."""

    @classmethod
    def setUpClass(cls):
        load_server()
        from backend import genres
        cls.g = genres

    def test_each_genre_named_in_every_language(self):
        for key, names in self.g.GENRES.items():
            self.assertEqual([lang for lang in LANGS if not names.get(lang)], [], key)
            self.assertEqual(set(names) - {*LANGS, "also"}, set(), key)

    def test_no_name_of_two_genres(self):
        of = {}
        for key, names in self.g.GENRES.items():
            for name in (key, *(names[lang] for lang in LANGS), *names.get("also", [])):
                self.assertTrue(self.g.genre_fold(name), name)
                of.setdefault(self.g.genre_fold(name), set()).add(key)
        self.assertEqual({n: k for n, k in of.items() if len(k) > 1}, {})

    def test_the_names_of_tmdb(self):
        films = {lang: names.split("|") for lang, names in TMDB.items()}
        for lang, names in films.items():
            self.assertEqual([self.g.genre_key(n) for n in names], [n.lower() for n in films["en"]], lang)
        self.assertEqual([self.g.genre_key(n) for n in SERIES], [n.lower() for n in SERIES], "genres of their own")

    def test_other_names_and_spellings(self):
        for name, key in {"Sci-Fi": "science fiction", "SciFi": "science fiction", "sci fi": "science fiction", "Doku": "documentary",
                          "Dokumentation": "documentary", "KRIMI": "crime", " Komödie ": "comedy", "Komo\u0308die": "comedy",
                          "Comedie": "comedy", "Children": "kids", "Talk Show": "talk", "Suspense": "thriller",
                          "Action and Adventure": "action & adventure"}.items():
            self.assertEqual(self.g.genre_key(name), key, name)
        for name in ("Heimatfilm", "Film-Noir", "Romantische Komödie", "Krimikomödie", "アニメ", "", "?"):
            self.assertIsNone(self.g.genre_key(name), name)
            self.assertEqual(self.g.genre_name(name), name)

    def test_the_line_in_the_players_info_panel(self):
        from backend import core, playback
        was, line = core.LANG, lambda *genres: playback.about_item({"Type": "Movie", "ProductionYear": 2020, "Genres": list(genres)})["line"]
        self.addCleanup(setattr, core, "LANG", was)
        core.LANG = "de"
        self.assertEqual(line("Comedy", "Komödie", "Crime", "Drama"), "2020 · Komödie, Krimi", "one under two names once")
        self.assertEqual(line("Heimatfilm", "War"), "2020 · Heimatfilm, Kriegsfilm")
        core.LANG = "en"
        self.assertEqual(line("Komödie", "Krimi"), "2020 · Comedy, Crime")
        self.assertEqual(playback.about_item({"Type": "Movie", "ProductionYear": 2020})["line"], "2020")


class OwnChannelNamesTest(unittest.TestCase):
    """One's own channels (backend/tv.py) by genre: their names, and those left out in the settings."""

    def start(self, conf=None, **genres):
        self.mock = MockJellyfin().start()
        self.addCleanup(self.mock.stop)
        for iid, names in genres.items():
            self.mock.lib.set_genres(iid, *names)
        self.backend = Backend(self.mock.url, language=None, env={"KINO_OWN_MIN": "4", "KINO_LANG": "de"}, conf=conf).start()
        self.addCleanup(self.backend.stop)

    def own(self):
        return {c["id"]: c["name"] for c in self.backend.request("/tv/own")[1]["own"]}

    def test_in_the_language_chosen_and_at_once(self):
        self.start(m1=["Heimatfilm"], m4=["Heimatfilm"], m7=["Heimatfilm"], m10=["Heimatfilm"], m2=["Komödie"])
        self.assertEqual(self.own(), {"own-g-comedy": "Komödie", "own-g-drama": "Drama", "own-g-heimatfilm": "Heimatfilm",
                                      "own-d-2010": "Filme der 2010er"}, "most are Comedy, and still the German name")
        self.assertEqual(self.backend.request("/settings", {"language": "en"})[0], 200)
        self.assertEqual(self.own(), {"own-g-comedy": "Comedy", "own-g-drama": "Drama", "own-g-heimatfilm": "Heimatfilm",
                                      "own-d-2010": "Movies of the 2010s"}, "not the names they were made with")
        self.assertIn({"id": "own-g-comedy", "name": "Comedy"}, self.backend.request("/settings")[1]["ownchannels"])

    def test_left_out_stays_left_out(self):
        horror = {f"m{i}": ["Horreur"] for i in (1, 4, 7, 10)}
        # the ids from before the table: of a genre known then, and of one that was not
        self.start(conf={"tvoff": ["own-g-comedy", "own-g-horreur"]}, **horror)
        self.assertEqual(set(self.own()), {"own-g-drama", "own-d-2010"})
        s = self.backend.request("/settings")[1]
        self.assertEqual(s["tvoff"], ["own-g-comedy", "own-g-horror"], "by its id now, so the settings can show it again")
        self.assertIn("own-g-horror", [c["id"] for c in s["ownchannels"]])
        self.assertEqual(self.backend.request("/settings", {"tvoff": ["own-g-comedy"]})[0], 200)
        self.assertEqual(self.own()["own-g-horror"], "Horror")
        self.assertEqual(json.loads((Path(self.backend.conf) / "config.json").read_text())["tvoff"], ["own-g-comedy"])


@unittest.skipUnless(HAVE_CHROMIUM, "needs chromium")
class UiGenresTest(UiBase):
    """The filter of a library and the line under a title, Matinee in German."""
    language = "de"

    def setUp(self):
        super().setUp()
        lib = self.mock.lib
        lib.set_genres("m1", "Comedy", "Komödie", "Crime")
        for iid, names in {"m2": ["Komödie"], "m3": ["Krimi"], "m4": ["Heimatfilm"], "m5": ["Western"], "m6": ["War"],
                           "m7": ["Action & Adventure"], "s1": ["Comedy", "Kids"]}.items():
            lib.set_genres(iid, *names)
        self.b.js("genreCache.clear(); libCache.clear()")

    def open(self, id="lm", type="movies", **args):
        self.b.js(f"navigate('library', {json.dumps({'id': id, 'name': f'Library {id}', 'type': type, **args})})")
        self.b.wait_js(f"document.querySelector('.grid-page h1')?.textContent.startsWith('Library {id}') && document.querySelector('[data-opt=genre]')", msg="its genres")

    def genres(self):
        return self.texts("[data-opt=genre]")

    def choose(self, name, cards):
        self.b.js(f"focusEl([...document.querySelectorAll('[data-opt=genre]')].find((c) => c.textContent === {json.dumps(name)}))")
        self.b.key("Enter")
        self.b.wait_js(f"document.querySelector('[data-opt=genre].sel')?.textContent === {json.dumps(name)}", msg=f"{name} chosen")
        self.assertEqual(sorted(self.cards()), sorted(cards), name)
        self.assertEqual(self.focus_text(), name, "the focus stays on it")

    def test_a_library_in_two_languages(self):
        self.open()
        # m8 to m12 keep the fake one's Comedy, Drama, Action
        self.assertEqual(self.genres(), ["Alle Genres", "Action", "Action & Abenteuer", "Drama", "Heimatfilm", "Komödie", "Kriegsfilm",
                                         "Krimi", "Western"], "each once, in German, by the names shown")
        self.choose("Komödie", ["Movie 1", "Movie 2", "Movie 8", "Movie 11"])  # under either name, or both
        self.choose("Krimi", ["Movie 1", "Movie 3"])
        self.choose("Kriegsfilm", ["Movie 6"])  # one name only, the other language's
        self.choose("Heimatfilm", ["Movie 4"])  # not in the table: as it is, and it filters
        self.choose("Alle Genres", [f"Movie {i}" for i in range(1, 13)])

    def test_the_line_under_a_title(self):
        self.b.js("navigate('item', { id: 'm1' })")
        self.b.wait_js("current.name === 'item' && document.querySelector('.hero .meta')")
        line = self.texts(".hero .meta span")
        self.assertIn("Komödie, Krimi", line, "in German, one under two names once")

    def test_the_same_genre_in_films_and_series(self):
        self.open("lt", "tvshows")
        self.assertEqual(self.genres(), ["Alle Genres", "Kinder", "Komödie"])
        self.choose("Komödie", ["Test Show"])
        # a library of both
        for iid in ("m2", "m3", "s1"):
            self.mock.lib.items[iid]["ParentId"] = "lx"
        self.open("lx", None)
        self.assertEqual(self.genres(), ["Alle Genres", "Kinder", "Komödie", "Krimi"])
        self.choose("Komödie", ["Movie 2", "Test Show"])

    def test_another_language_keeps_the_genre_chosen(self):
        self.open(genre="comedy")
        self.assertEqual(self.texts("[data-opt=genre].sel"), ["Komödie"])
        self.addCleanup(self.backend.request, "/settings", {"language": "de"})
        self.assertEqual(self.backend.request("/settings", {"language": "en"})[0], 200)
        self.b.js("location.reload()")
        self.b.wait_js("typeof LANG !== 'undefined' && LANG === 'en' && USER && current", msg="the page in English")
        self.open(genre="comedy")
        self.assertEqual(self.genres(), ["All Genres", "Action", "Action & Adventure", "Comedy", "Crime", "Drama", "Heimatfilm", "War",
                                         "Western"], "sorted anew")
        self.assertEqual(self.texts("[data-opt=genre].sel"), ["Comedy"])
        self.assertEqual(sorted(self.cards()), ["Movie 1", "Movie 11", "Movie 2", "Movie 8"])

    def test_a_genre_gone_from_the_library(self):
        self.open(genre="romance")
        self.assertEqual(self.texts("[data-opt=genre].sel"), ["Alle Genres"])
        self.assertEqual(len(self.cards()), 12)

    def test_the_page_knows_the_same_names_as_the_backend(self):
        load_server()
        from backend import genres
        names = [n for lang in TMDB.values() for n in lang.split("|")] + [n for g in genres.GENRES.values() for n in g.get("also", [])]
        names += ["Komo\u0308die", " sci  fi ", "KRIMI", "Heimatfilm", "アニメ", "constructor", "__proto__", "", "?"]
        self.assertEqual(self.b.js(f"{json.dumps(names)}.map((n) => genreKey(n) ?? null)"), [genres.genre_key(n) for n in names])
        self.assertEqual(self.b.js(f"{json.dumps(names)}.map(genreFold)"), [genres.genre_fold(n) for n in names])


if __name__ == "__main__":
    unittest.main()

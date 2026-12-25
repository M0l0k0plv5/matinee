"use strict";

// The genres of films and series, for the page and for the backend (backend/genres.py): a library filled in several
// languages has a genre under several names ("Comedy", "Komödie"), which are shown as one, in Matinee's language.
// By each genre's one name: what it is called in each language, and other names it goes by ("also"). A name in any of
// the languages is known whatever Matinee's own is. How it is written does not count: capitals, accents, spaces and
// signs are left out (genreFold). A genre not in here is shown as the server calls it.
//
// - The names are those of TMDB, Jellyfin's usual source, and of TheTVDB. TMDB leaves some genres of series in English
//   in every language ("Kids", "News", "Talk"): they have a word of their own here.
// - "Action & Adventure", "Sci-Fi & Fantasy" and "War & Politics" are genres of their own, as TMDB has them for series:
//   it does not say which of the two a series is, so counted among both, a space opera would be fantasy.
// - "Suspense" is TMDB's Spanish name of Thriller, and TheTVDB's for the same: one genre. Mystery is another.
// - The one name is also in a channel's id ("own-g-comedy", backend/tv.py), by which the settings keep those left
//   out: it must not change.
//
// The backend reads the braces below as JSON: only that in them (quoted names, no comments, no comma at the end).
const GENRES = {
  "action": { "en": "Action", "de": "Action", "fr": "Action", "es": "Acción", "nl": "Actie", "also": ["Actionfilm", "Actionserie"] },
  "adventure": { "en": "Adventure", "de": "Abenteuer", "fr": "Aventure", "es": "Aventura", "nl": "Avontuur", "also": ["Abenteuerfilm"] },
  "animation": { "en": "Animation", "de": "Animation", "fr": "Animation", "es": "Animación", "nl": "Animatie", "also": ["Animated", "Animationsfilm", "Zeichentrick", "Zeichentrickfilm", "Dessin animé", "Dibujos animados"] },
  "anime": { "en": "Anime", "de": "Anime", "fr": "Anime", "es": "Anime", "nl": "Anime" },
  "biography": { "en": "Biography", "de": "Biografie", "fr": "Biographie", "es": "Biografía", "nl": "Biografie", "also": ["Biographical", "Biopic"] },
  "comedy": { "en": "Comedy", "de": "Komödie", "fr": "Comédie", "es": "Comedia", "nl": "Komedie" },
  "crime": { "en": "Crime", "de": "Krimi", "fr": "Crime", "es": "Crimen", "nl": "Misdaad", "also": ["Kriminalfilm", "Policier", "Policíaco", "Policíaca"] },
  "documentary": { "en": "Documentary", "de": "Dokumentarfilm", "fr": "Documentaire", "es": "Documental", "nl": "Documentaire", "also": ["Documentaries", "Doku", "Dokumentation", "Dokumentarserie", "Dokuserie"] },
  "drama": { "en": "Drama", "de": "Drama", "fr": "Drame", "es": "Drama", "nl": "Drama" },
  "family": { "en": "Family", "de": "Familie", "fr": "Familial", "es": "Familia", "nl": "Familie", "also": ["Familienfilm", "Famille"] },
  "fantasy": { "en": "Fantasy", "de": "Fantasy", "fr": "Fantastique", "es": "Fantasía", "nl": "Fantasy", "also": ["Fantasie"] },
  "food": { "en": "Food", "de": "Essen & Kochen", "fr": "Cuisine", "es": "Cocina", "nl": "Eten & koken", "also": ["Cooking", "Kochen", "Koken"] },
  "game show": { "en": "Game Show", "de": "Spielshow", "fr": "Jeu télévisé", "es": "Concurso", "nl": "Spelshow" },
  "history": { "en": "History", "de": "Historie", "fr": "Histoire", "es": "Historia", "nl": "Historisch", "also": ["Historical", "Geschichte", "Historisches", "Historienfilm", "Historique", "Histórico", "Geschiedenis"] },
  "home and garden": { "en": "Home & Garden", "de": "Haus & Garten", "fr": "Maison & jardin", "es": "Casa y jardín", "nl": "Huis & tuin", "also": ["Home and Garden", "Haus und Garten", "Maison et jardin", "Huis en tuin"] },
  "horror": { "en": "Horror", "de": "Horror", "fr": "Horreur", "es": "Terror", "nl": "Horror", "also": ["Horrorfilm", "Épouvante", "Épouvante-horreur"] },
  "kids": { "en": "Kids", "de": "Kinder", "fr": "Enfants", "es": "Infantil", "nl": "Kinderen", "also": ["Children", "Children's", "Kinderfilm", "Kinderserie", "Jeunesse", "Niños", "Jeugd"] },
  "martial arts": { "en": "Martial Arts", "de": "Kampfkunst", "fr": "Arts martiaux", "es": "Artes marciales", "nl": "Vechtsport", "also": ["Martial-Arts-Film"] },
  "mini-series": { "en": "Miniseries", "de": "Miniserie", "fr": "Mini-série", "es": "Miniserie", "nl": "Miniserie" },
  "music": { "en": "Music", "de": "Musik", "fr": "Musique", "es": "Música", "nl": "Muziek", "also": ["Musikfilm"] },
  "musical": { "en": "Musical", "de": "Musical", "fr": "Comédie musicale", "es": "Musical", "nl": "Musical" },
  "mystery": { "en": "Mystery", "de": "Mystery", "fr": "Mystère", "es": "Misterio", "nl": "Mysterie" },
  "news": { "en": "News", "de": "Nachrichten", "fr": "Actualités", "es": "Noticias", "nl": "Nieuws", "also": ["Informations"] },
  "reality": { "en": "Reality", "de": "Reality", "fr": "Téléréalité", "es": "Telerrealidad", "nl": "Reality", "also": ["Reality TV", "Reality Show"] },
  "romance": { "en": "Romance", "de": "Liebesfilm", "fr": "Romance", "es": "Romance", "nl": "Romantiek", "also": ["Romantic", "Romantik", "Romántico", "Romantisch"] },
  "science fiction": { "en": "Science Fiction", "de": "Science-Fiction", "fr": "Science-fiction", "es": "Ciencia ficción", "nl": "Sciencefiction", "also": ["Sci-Fi", "SF", "Science-Fiction-Film"] },
  "soap": { "en": "Soap", "de": "Seifenoper", "fr": "Feuilleton", "es": "Telenovela", "nl": "Soap", "also": ["Soap Opera"] },
  "sport": { "en": "Sport", "de": "Sport", "fr": "Sport", "es": "Deportes", "nl": "Sport", "also": ["Sports", "Sportfilm", "Deporte"] },
  "talk": { "en": "Talk Show", "de": "Talkshow", "fr": "Talk-show", "es": "Programa de entrevistas", "nl": "Talkshow", "also": ["Talk"] },
  "thriller": { "en": "Thriller", "de": "Thriller", "fr": "Thriller", "es": "Suspense", "nl": "Thriller" },
  "travel": { "en": "Travel", "de": "Reisen", "fr": "Voyage", "es": "Viajes", "nl": "Reizen", "also": ["Reise"] },
  "tv movie": { "en": "TV Movie", "de": "Fernsehfilm", "fr": "Téléfilm", "es": "Película de TV", "nl": "Tv-film", "also": ["TV-Film", "Television Movie", "Televisiefilm"] },
  "war": { "en": "War", "de": "Kriegsfilm", "fr": "Guerre", "es": "Bélica", "nl": "Oorlog", "also": ["Krieg", "Guerra", "Bélico", "Oorlogsfilm"] },
  "western": { "en": "Western", "de": "Western", "fr": "Western", "es": "Western", "nl": "Western" },
  "action & adventure": { "en": "Action & Adventure", "de": "Action & Abenteuer", "fr": "Action & aventure", "es": "Acción y aventura", "nl": "Actie & avontuur", "also": ["Action and Adventure", "Action und Abenteuer", "Action et aventure", "Acción & aventura", "Actie en avontuur"] },
  "sci-fi & fantasy": { "en": "Sci-Fi & Fantasy", "de": "Science-Fiction & Fantasy", "fr": "Science-fiction & fantastique", "es": "Ciencia ficción y fantasía", "nl": "Sciencefiction & fantasy", "also": ["Sci-Fi and Fantasy", "Science-Fiction und Fantasy", "Science-fiction et fantastique", "Ciencia ficción & fantasía", "Sciencefiction en fantasy"] },
  "war & politics": { "en": "War & Politics", "de": "Krieg & Politik", "fr": "Guerre & politique", "es": "Guerra y política", "nl": "Oorlog & politiek", "also": ["War and Politics", "Krieg und Politik", "Guerre et politique", "Guerra & política", "Oorlog en politiek"] }
};

const genreFold = (name) => String(name ?? "").normalize("NFKD").toLowerCase().replace(/[^\p{L}\p{N}]/gu, "");
const GENRE_KEYS = new Map(Object.entries(GENRES).flatMap(([key, { also = [], ...names }]) =>
  [key, ...Object.values(names), ...also].map((name) => [genreFold(name), key])));
// a genre's one name, or undefined for one not known
const genreKey = (name) => GENRE_KEYS.get(genreFold(name));
// a genre in Matinee's language, one not known as it is
const genreName = (name) => GENRES[genreKey(name)]?.[LANG] ?? name;
// a title's genres in Matinee's language, one it has under two names once
const genreNames = (names) => [...new Set((names ?? []).map(genreName))];

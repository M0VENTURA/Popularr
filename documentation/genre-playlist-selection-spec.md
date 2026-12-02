# Popularr — Final Genres and Playlist Selection Specification

Implement in the test environment first; compare output with current behaviour before deploying.

## 0. Scope
Changes:
- Final Genres building/writing (music genres + appended tags).
- Playlist eligibility/selection/dedupe/artist cap/ordering for genre playlists (`<Genre> - Top Tracks`), genre covers (`<Family> - Great Covers`), genre Christmas (`<Family> Christmas`) plus one `Top Christmas`.

Does not change:
- Popularity/final_score calculation (separate fix already implemented: final_score is now raw/catalogue-wide).
- Star calculation.
- Provider fetching.

## 1. Configuration
Use these keys; map NEW keys into the existing schema style if an equivalent exists.

```yaml
genres:
  selection:
    max_genres: 3
    remove_generic_parents: true
    enforce_on_write: true
  tags:
    order: [Cover, Live, Acoustic, Remix, Christmas, Soundtrack, Comedy]
    aliases:
      holiday: Christmas
      holiday music: Christmas
      christmas music: Christmas
      xmas: Christmas
      live recording: Live
      remixed: Remix
      ost: Soundtrack
      comedy rock: null
  fallback:
    order: [album, artist]
    album_min_share: 0.5
    artist_top_n: 3
  synonyms:
    hip hop: Hip-Hop
    hip-hop: Hip-Hop
    britpop: Brit Pop
    synth-pop: Synthpop
    synth pop: Synthpop
    rock and roll: Rock & Roll
    "children's music": "Children's Music"
    hardcore hip hop: Hardcore Hip-Hop
  parent_overrides:
    Post-Punk: Alternative Rock
    Post-Punk Revival: Alternative Rock
    Dance-Punk: Alternative Rock
    Punk Blues: Blues Rock
    Coldwave: Alternative Rock
    Gothic Rock: Alternative Rock

playlists:
  excluded_artists: [Disturbed]
  dedupe:
    enabled: true
    key: [artist_normalised, title_normalised]
    strip_title_qualifiers: [remaster, remastered, radio edit, radio mix, single version, album version, deluxe, edition, extended, expanded, edited, mono, stereo, explicit, clean, bonus track, "\\d{4} mix"]
    keep_separate_tags: [Live, Acoustic, Remix]
    canonical_preference: [non_live, highest_stars, highest_final_score]
  genre:
    min_tracks: 75
    delete_below: 60
    max_tracks: 300
    allowed_stars: [5, 4]
    max_per_artist: 5
    match_genres_considered: 3
    exclude_tags: [Christmas, Live]
    order_mode: random
  cover:
    min_tracks: 50
    max_tracks: 150
    allowed_stars: [5, 4]
    max_per_artist: 5
    require_tags: [Cover]
    exclude_tags: [Christmas]
    order_mode: random
  christmas:
    enabled: true
    min_tracks: 50
    max_tracks: 150
    allowed_stars: [5, 4, 3]
    max_per_artist: 10
    require_tags: [Christmas]
    order_mode: random
    top_christmas:
      enabled: true
      name: Top Christmas
      max_tracks: 150
  shuffle:
    interleave_artists: true
    reshuffle: weekly
```

## 2. Building Final Genres (write path)
1. Collect candidates (LB/MB/Last.fm/Discogs).
2. Normalise: trim, case-fold, `‐`→`-`, synonyms. Write canonical Title Case, never raw lowercase.
3. Split tags vs music using tags.order/aliases.
4. Select music genres via existing scoring/vocabulary/remove_generic_parents, max 3.
5. Fallback if music empty: album genre (>=album_min_share of album tracks), then artist top_n across artist tracks, else log `NO_MUSIC_GENRE`.
6. Deduplicate tags; Holiday→Christmas (never both).
7. Write `music + tags`, tags in tags.order. Example `Heavy Metal; Progressive Metal; Cover; Live`.
8. If enforce_on_write: fail write + log track if >3 music genres, duplicate entries, lowercase raw tags, or tags before music. Never silently persist.

Christmas detection: provider tag alias OR title/album regex:
`christmas|xmas|x-mas|santa|sleigh|jingle|noel|mistletoe|rudolph|snowman|silent night|holy night|feliz navidad|hark the herald|deck the hall|o come all ye|away in a manger|winter wonderland`
Log title/album matches `CHRISTMAS_BY_TITLE`.

## 3. Genre families
First match wins after parent_overrides.
- Punk: Punk, Punk Rock, Skate Punk, Street Punk, Hardcore Punk, Melodic Hardcore, Pop Punk, Anarcho-Punk, Horror Punk, Celtic Punk, Folk Punk, Oi!, Crust Punk, D-Beat, Ska Punk, Hardcore
- Metal: contains metal, ends in core except punk list, Djent
- Hip-Hop: contains hip-hop/rap, Grime, Trap
- Rock: contains rock, Grunge, Post-Grunge, Emo, Shoegaze, New Wave, Brit Pop, + overrides
- Pop: contains pop, K-Pop, Synthpop, Disco
- Country: contains country, Bluegrass, Americana
- Jazz: contains jazz, Swing, Big Band, Lounge, Easy Listening, Traditional Pop
- Soul/Blues: contains soul/r&b/gospel/blues, Funk
- Electronic: Electronic, Electro, EBM, Techno, House, Industrial, Trance, Ambient, Breakbeat, Big Beat, Synthwave, Downtempo, IDM, EDM
- Folk: contains folk, Celtic, Medieval, Neofolk
- Classical: contains classical, Choral, Orchestral, Opera
- Children's: Children's Music
Family = most common family across up to 3 music genres; ties first listed genre. No music → Unclassified.

## 4. Eligibility
Common: merged tracks only; excluded_artists excluded; first 3 music genres only (tags never match genre); stars in allowed_stars.
4.1 Genre playlist G:
- Specific genre: G present → eligible.
- Broad (Rock, Metal, Pop, Hardcore, Industrial, Electronic, Folk, Alternative Rock): eligible if G only music genre, or G first and no other music genre in different family, or another music genre same family as G.
- Punk/Punk Rock: eligible if Punk Rock present, or >=2 Punk-family genres, or Punk only music genre.
Exclude Christmas; exclude Live unless no non-live version exists.
4.2 Cover: tagged Cover, not Christmas, family matches; Unclassified covers excluded.
4.3 Christmas: Family playlists tagged Christmas + family; Top Christmas all Christmas any family. Christmas never genre/cover.

## 5. Selection
For each star descending (5,4,3 if allowed):
- pool star tracks sorted final_score desc, then lastfm_listeners desc, artist, title.
- stop at max_tracks; skip artist at max_per_artist; add.
If selected < min_tracks: do not create; if exists and selected < delete_below delete.
Else shuffle (§7), write.
Artist cap counts normalized primary artist (case/accents/& vs and/feat removed).

## 6. Duplicate merge (before eligibility/cap)
- Key normalized primary artist + normalized title with strip_title_qualifiers removed (brackets or after " - ").
- Live/Acoustic/Remix append tag to key, not merged with studio.
- Keep canonical: non-live, then original studio over compilation/Greatest Hits/Best of/soundtrack, then highest stars, then highest final_score.
- All copies inherit canonical stars for playlist purposes; log DUPLICATE_MERGED.
- Only canonical appears.

## 7. Ordering
- Shuffle seed per playlist per ISO week: hash(name + ISO week); stable within week.
- If interleave_artists: one pass swapping adjacent same-artist with nearest later different artist.

## 8. Acceptance tests (must add)
1 Cover; Heavy Metal; Progressive Metal → Heavy Metal; Progressive Metal; Cover
2 Holiday; Christmas; Pop → Pop; Christmas
3 Only Cover, album mostly Punk → Punk; Cover
4 Elvis 45 genres → <=3 music + tags
5 lowercase raw → Title Case
6 Nick Cave Red Right Hand not Punk, eligible Alternative Rock
7 Eisbrecher not Punk, eligible Industrial Metal
8 Converge Hardcore Punk; Metalcore not Punk, eligible Hardcore Punk and Metalcore
9 blink-182 Pop Punk only → Pop Punk - Top Tracks
10 The Cure Gothic Rock; Post-Punk never Gothic Metal/Punk
11 same title single 3★ vs compilation 5★ → one track
12 genre playlist no artist >5, no star<4, <=300, >=75 else not created
13 cover all Cover, none Christmas, 50-150
14 Christmas all Christmas, <=10/artist, 3★ only after 4-5★, 50-150
15 same ISO week same order; next week different

## 9. Report
Counts: tracks rewritten, NO_MUSIC_GENRE, CHRISTMAS_BY_TITLE, DUPLICATE_MERGED, validation failures. Per playlist pool/selected/star counts/distinct artists/created/skipped/deleted.
Rerating the genre and playlist button on config must use the new implementation.

Prerequisite already completed separately: final_score is now catalogue-wide/raw, popularity remains album-relative.

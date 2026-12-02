"""Yoinker: a private, shared music library. Search -> the server downloads the audio -> everyone can listen."""
import asyncio
import json
import re
import subprocess
import threading
import time
from pathlib import Path
from urllib.parse import urlparse

import httpx
from fastapi import Depends, FastAPI, File, Form, HTTPException, Request, Response, UploadFile
from fastapi.responses import FileResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel
from songstore import AUDIO

import artists
import auth
import i18n
import catalog as cat
import library as lib
import pages
from db import DATA
import search as se
import social
import groups
import migrate
import playlists
import classical

app = FastAPI(title="Yoinker")


@app.middleware("http")
async def _language(request: Request, call_next):
    i18n.set_lang(i18n.lang_of(request.headers))
    return await call_next(request)
WEB = Path(__file__).resolve().parent.parent / "web" / "dist"


@app.on_event("startup")
def _startup():
    lib.start()


@app.get("/api/healthz")
def healthz():
    return {"ok": True}


# ---------- accounts ----------

class Credentials(BaseModel):
    name: str
    password: str
    invite: str | None = None


TUTORIALS = ("web", "pod")   # the full site / Windows app, and iPod mode on a phone


@app.get("/api/me")
def me(user=Depends(auth.current_user)):
    """Who's signed in, and which first-run tutorials they've done (each person does each once)."""
    from db import conn
    done = {r["flag"].split(":", 1)[1] for r in conn().execute(
        "select flag from user_flags where user_id = ? and flag like 'tutorial:%'", (user["id"],))}
    return {**user, "tutorials": {t: t in done for t in TUTORIALS}}


class TutorialDone(BaseModel):
    which: str
    done: bool = True


@app.post("/api/tutorial")
def tutorial_done(body: TutorialDone, user=Depends(auth.current_user)):
    """Finished (or skipped) a tutorial; done: false starts it again next time (the ? button)."""
    from db import conn
    if body.which not in TUTORIALS:
        raise HTTPException(400, "unknown tutorial")
    if body.done:
        conn().execute("insert or replace into user_flags (user_id, flag, at) values (?, ?, ?)",
                       (user["id"], f"tutorial:{body.which}", time.time()))
    else:
        conn().execute("delete from user_flags where user_id = ? and flag = ?", (user["id"], f"tutorial:{body.which}"))
    return {"ok": True}


@app.get("/api/admin")
def admin(user=Depends(auth.current_user)):
    """Everyone, for an admin: their libraries, listening and devices, and what was played lately. Anyone else
    gets a 404, as if there were no such page."""
    if not user["is_admin"]:
        raise HTTPException(404, "Not Found")
    from db import conn
    c = conn()
    people = []
    for u in c.execute("select u.id, u.name, u.is_admin, u.created, i.name as invited_by from users u "
                       "left join users i on i.id = u.invited_by order by u.created"):
        n_songs = c.execute("select count(*) from user_songs where user_id = ?", (u["id"],)).fetchone()[0]
        plays = c.execute("select count(*), max(played_at), sum(radio) from plays where user_id = ?", (u["id"],)).fetchone()
        week = c.execute("select count(*) from plays where user_id = ? and played_at > ?",
                         (u["id"], time.time() - 7 * 86400)).fetchone()[0]
        devices = [dict(d) for d in c.execute("select name, created, last_seen from devices where user_id = ?", (u["id"],))]
        top = social.top_artists(u["id"], 3, since_days=3650)
        people.append({"id": u["id"], "name": u["name"], "is_admin": bool(u["is_admin"]), "created": u["created"],
                       "invited_by": u["invited_by"], "songs": n_songs, "plays": plays[0], "last_played": plays[1],
                       "smart_plays": plays[2] or 0, "plays_week": week, "devices": devices, "top_artists": top})
    recent = [dict(r) for r in c.execute(
        "select p.played_at, p.title, p.artist, p.radio, u.name as user from plays p join users u on u.id = p.user_id "
        "order by p.played_at desc limit 40")]
    store = [lib.store.get(sid) for sid in lib.store.ids()]
    songs = [d for d in store if d and d.get("music_status")]
    stats = {"store_songs": len(songs), "ready": sum(d.get("music_status") == "ready" for d in songs),
             "smart_songs": sum(bool(d.get("music_radio")) for d in songs),
             "invites_open": c.execute("select count(*) from invites where (used_by is null or reusable = 1) "
                                       "and (expires is null or expires > ?)", (time.time(),)).fetchone()[0]}
    return {"people": people, "recent": recent, "stats": stats, "invites": auth.invites()}


@app.get("/api/setup")
def setup():
    """Whether the site still needs its first (admin) account, which needs no invite."""
    from db import conn
    return {"first_user": conn().execute("select count(*) from users").fetchone()[0] == 0}


@app.post("/api/register")
def register(body: Credentials, resp: Response):
    user = auth.register(body.name, body.password, body.invite)
    auth.start_session(resp, user["id"])
    return me(user)   # (with the tutorials: a new account is shown its tutorial straight away)


@app.post("/api/login")
def login(body: Credentials, resp: Response):
    user = auth.login(body.name, body.password)
    auth.start_session(resp, user["id"])
    return me(user)


@app.post("/api/logout")
def logout(req: Request, resp: Response):
    auth.end_session(req, resp)
    return {"ok": True}


class DeviceBody(BaseModel):
    name: str = "iPod"


@app.post("/api/devices")
def add_device(body: DeviceBody, user=Depends(auth.current_user)):
    """Pair an iPod (the browser extension): it gets its own token to fetch music with."""
    return auth.add_device(user, body.name)


@app.get("/api/devices")
def list_devices(user=Depends(auth.current_user)):
    return auth.devices(user)


@app.delete("/api/devices/{did}")
def remove_device(did: int, user=Depends(auth.current_user)):
    auth.remove_device(user, did)
    return {"ok": True}


@app.post("/api/invites")
def invite(user=Depends(auth.current_user)):
    return auth.create_invite(user["id"])


def _admin(user=Depends(auth.current_user)) -> dict:
    if not user["is_admin"]:
        raise HTTPException(404, "Not Found")   # as if there were no such page
    return user


class NewInvite(BaseModel):
    reusable: bool = False


@app.post("/api/admin/invites")
def admin_invite(body: NewInvite | None = None, user=Depends(_admin)):
    return auth.create_invite(user["id"], reusable=bool(body and body.reusable))


class InviteChange(BaseModel):
    reusable: bool


@app.patch("/api/admin/invites/{code}")
def admin_change_invite(code: str, body: InviteChange, _=Depends(_admin)):
    if not auth.set_reusable(code, body.reusable):
        raise HTTPException(404, i18n.tr("No such invite", "没有这个邀请码"))
    return {"ok": True}


@app.delete("/api/admin/invites/{code}")
def admin_delete_invite(code: str, _=Depends(_admin)):
    if not auth.delete_invite(code):
        raise HTTPException(409, i18n.tr("Already used (or gone)", "已经用过了（或已删除）"))
    return {"ok": True}


# ---------- search + library ----------

class CatalogSong(BaseModel):
    title: str
    artist: str
    album: str | None = None
    duration: float | None = None
    artwork: str | None = None
    album_id: int | None = None   # the store's album id (the album page opens by it)


@app.get("/api/catalog")
def catalog_search(q: str, user=Depends(auth.current_user)):
    """Songs by name (one per song per artist), each marked if it's in the library or already downloaded; plus the
    artists and albums of that name, and the top result when the search is a name (an artist's or an album's)."""
    if not q.strip():
        return {"songs": [], "artists": [], "albums": [], "top": None}
    try:
        songs = cat.search(q)
        artists = cat.artists(q)
        albums = cat.albums(q)
    except Exception as e:
        raise HTTPException(502, i18n.tr(f"Search failed: {e}", f"搜索失败：{e}"))
    # songs that really are what was searched (all its words in the name, artist or album): few means the store
    # hardly knows it, and the web app looks on YouTube too
    matched = sum(cat.relevance(q, x["title"], x["artist"], x.get("album")) == 1 for x in songs)
    docs: set[str] = set()
    songs = mark(songs, user, docs)
    # songs on the server the store doesn't have (named by whoever added them): for everyone who searches
    local = lib.local_search(q, user, docs)
    # albums the store doesn't have (Chinese film scores...): NetEase's, when their name is what was searched
    # ("ost", "原声", "专辑" are hints, not part of the name: a soundtrack was asked for, those go first)
    core, ost = pages.album_query(q)
    have = {(pages.flat(a["title"]), pages.flat(cat.lead_artist(a["artist"]))) for a in albums}
    more = [a for a in pages.netease_albums(core) if cat.relevance(core, a["title"], a["artist"], None) == 1
            and (pages.flat(a["title"]), pages.flat(cat.lead_artist(a["artist"]))) not in have]
    good = [a for a in albums if cat.relevance(core, a["title"], a["artist"], None) == 1]
    if more or ost:
        # first when none of the store's is really what was searched
        albums = good + more + [a for a in albums if a not in good]
        if ost:
            albums.sort(key=lambda a: not pages.is_soundtrack(a["title"]))   # stable: otherwise as they were
    return {"songs": songs, "artists": artists, "albums": albums, "top": cat.top_result(q, artists, albums, songs),
            "matched": matched + len(local), "local": local}


class AlbumAdd(BaseModel):
    key: str
    id: int | None = None


@app.post("/api/album/add")
def album_add(body: AlbumAdd, req: Request, user=Depends(auth.current_user)):
    """Every track of the album into the library, downloading what isn't on the server yet."""
    artist, title, known_id = pages.resolve_album(body.key)
    a = pages.album(artist, title, i18n.lang_of(req.headers), body.id or known_id)
    if not a:
        raise HTTPException(404, i18n.tr("Album not found", "没找到这张专辑"))
    mine = lib.owned(user)
    pool = lib.known()
    todo = [t for t in a["tracks"] if not ((d := lib.find(t, pool)) and d["id"] in mine)]
    return lib.add_album(todo, user)


def mark(songs: list[dict], user: dict, docs: set[str] | None = None) -> list[dict]:
    """Catalog songs: which are in this person's library (song_id) and which the store has already (instant:
    someone else, or the karaoke site, downloaded it)."""
    pool = lib.known()
    mine = lib.owned(user)
    for r in songs:
        doc = lib.find(r, pool)
        in_lib = doc and doc["id"] in mine
        r["song_id"] = doc["id"] if in_lib else None
        r["instant"] = bool(doc) and not in_lib   # the karaoke site already has it: adding takes a second
        if doc and docs is not None:
            docs.add(doc["id"])   # (the caller wants to know which store songs these are)
    return songs


@app.get("/api/foryou")
def for_you(fresh: bool = False, user=Depends(auth.current_user)):
    """猜你喜欢 (the search page before anything's searched)."""
    return mark(lib.for_you(user, fresh), user)


@app.get("/api/artist")
def artist_page(key: str, req: Request, user=Depends(auth.current_user)):
    """key: a slug (/artist/ZhouJieLun) or a name."""
    try:
        a = dict(pages.artist(pages.resolve("artist", key), i18n.lang_of(req.headers)))
    except Exception as e:
        raise HTTPException(502, i18n.tr(f"Couldn't load the artist: {e}", f"加载歌手失败：{e}"))
    a["top"] = mark([dict(s) for s in a["top"]], user)
    a["local"] = lib.by_artist([a["name"], pages.resolve("artist", key), *(a.get("aliases") or [])], user)
    a["slug"] = pages.remember("artist", a["name"])
    return a


@app.get("/api/artist/songs")
def artist_songs(key: str, langs: str = "", offset: int = 0, limit: int = 50, user=Depends(auth.current_user)):
    """The artist's songs, by language (langs: "zh,ja"; blank for all), a page at a time."""
    try:
        a = pages.artist_songs(pages.resolve("artist", key))
    except Exception as e:
        raise HTTPException(502, i18n.tr(f"Couldn't load the songs: {e}", f"加载歌曲失败：{e}"))
    want = {x for x in langs.split(",") if x}
    songs = [s for s in a["songs"] if not want or s["lang"] in want]
    page = [dict(s) for s in songs[max(0, offset):max(0, offset) + max(1, min(limit, 100))]]
    return {"langs": a["langs"], "total": len(songs), "songs": mark(page, user)}


@app.post("/api/artist/media")
def artist_media_upload(name: str = Form(...), kind: str = Form(...), file: UploadFile = File(...),
                        _=Depends(auth.current_user)):
    """Someone's own logo / photo / background for an artist (Chinese bands rarely have a logo online)."""
    ext = Path(file.filename or "x.png").suffix.lower()
    if kind not in pages.MEDIA_KINDS or ext not in (".png", ".jpg", ".jpeg", ".webp", ".gif", ".svg"):
        raise HTTPException(400, i18n.tr("Upload a PNG, JPG, WebP, GIF or SVG image", "请上传 PNG、JPG、WebP、GIF 或 SVG 图片"))
    data = file.file.read(10 * 1024 * 1024 + 1)
    if len(data) > 10 * 1024 * 1024:
        raise HTTPException(400, i18n.tr("Images can be at most 10 MB", "图片最大 10 MB"))
    pages.save_media(name, kind, data, ext)
    return pages.overrides(name)


@app.get("/api/artist/media")
def artist_media(name: str, kind: str, _=Depends(auth.current_user)):
    f = pages.media_file(name, kind) if kind in pages.MEDIA_KINDS else None
    if not f:
        raise HTTPException(404, "no picture")
    headers = {"Cache-Control": "private, max-age=31536000"}   # the URL carries the file's version
    if f.suffix == ".svg":
        headers["Content-Security-Policy"] = "script-src 'none'"   # an uploaded SVG must not run scripts
    return FileResponse(f, headers=headers)


# covers come from other sites, which don't allow reading their pixels; the album page needs them for its colours
COVER_HOSTS = ("mzstatic.com", "ytimg.com", "theaudiodb.com", "dzcdn.net", "music.126.net", "wikimedia.org", "hdslb.com")
_covers = httpx.Client(timeout=10, follow_redirects=True, headers={"User-Agent": "Yoinker/1.0 (https://music.sunnygong.com)"})


@app.get("/api/cover")
def cover_proxy(url: str, _=Depends(auth.current_user)):
    host = (urlparse(url).hostname or "").lower()
    if urlparse(url).scheme != "https" or not any(host == h or host.endswith("." + h) for h in COVER_HOSTS):
        raise HTTPException(400, "not a cover")
    r = None
    for _attempt in range(2):   # image CDNs drop the odd connection
        try:
            r = _covers.get(url)
            if r.status_code == 200 and r.headers.get("content-type", "").startswith("image/"):
                break
        except httpx.HTTPError:
            r = None
    if r is None or r.status_code != 200 or not r.headers.get("content-type", "").startswith("image/"):
        raise HTTPException(502, "cover unavailable")
    return Response(r.content, media_type=r.headers["content-type"], headers={"Cache-Control": "private, max-age=604800"})


@app.get("/api/album")
def album_page(key: str, req: Request, id: int | None = None, user=Depends(auth.current_user)):
    """key: "<artist slug>/<album slug>" or "<artist name>/<album title>"; id: the store's album id (exact)."""
    artist, title, known_id = pages.resolve_album(key)
    try:
        a = pages.album(artist, title, i18n.lang_of(req.headers), id or known_id)
    except Exception as e:
        raise HTTPException(502, i18n.tr(f"Couldn't load the album: {e}", f"加载专辑失败：{e}"))
    if not a:
        raise HTTPException(404, i18n.tr("Album not found", "没找到这张专辑"))
    return {**a, "tracks": mark([dict(s) for s in a["tracks"]], user),
            "slug": pages.remember_album(a["artist"], a["title"], a.get("id")), "artist_slug": pages.remember("artist", a["artist"])}


@app.get("/api/suggest")
def suggest(q: str, _=Depends(auth.current_user)):
    """While typing: artists whose name starts like this (the box adds the plain query itself)."""
    if not q.strip():
        return []
    try:
        return cat.suggest(q)
    except Exception:
        return []


@app.post("/api/songs/preview")
def preview(song: CatalogSong, user=Depends(auth.current_user)):
    """▶ on a song that isn't in the library: fetch it just to listen (it goes away later unless someone keeps it)."""
    try:
        return lib.quick(song.model_dump(), user, keep_it=False)
    except LookupError:
        raise HTTPException(404, i18n.tr("No reliable source found: try “Choose source”",
                                         "没找到靠谱的来源，试试「单独选取」"))


@app.post("/api/songs/quick")
def quick_add(song: CatalogSong, user=Depends(auth.current_user)):
    """快速下载: the store's copy if there is one, else the best upload (YouTube Music's official track first)."""
    try:
        return lib.quick(song.model_dump(), user)
    except LookupError:
        raise HTTPException(404, i18n.tr("No reliable source found: try “Choose source”",
                                         "没找到靠谱的来源，试试「单独选取」"))


@app.get("/api/uploads")
def uploads(q: str, user=Depends(auth.current_user)):
    """找不到的歌: YouTube Music songs and YouTube videos for the query; song_id when it's in the library."""
    if not q.strip():
        return []
    try:
        rows = cat.uploads(q)
    except Exception as e:
        raise HTTPException(502, i18n.tr(f"Search failed: {e}", f"搜索失败：{e}"))
    mine = lib.owned(user)
    for r in rows:
        sid = lib.song_id(r["source"], r["id"])
        r["song_id"] = sid if sid in mine else None
    return rows


@app.post("/api/sources")
def sources(song: CatalogSong, where: str = "youtube", _=Depends(auth.current_user)):
    """单独选取: uploads of a song to choose from, best first."""
    try:
        return cat.candidates(song.model_dump(), where)
    except Exception as e:
        raise HTTPException(502, i18n.tr(f"Search failed: {e}", f"搜索失败：{e}"))


class AddSong(BaseModel):
    source: str
    id: str
    url: str
    title: str = ""
    channel: str = ""
    duration: float | None = None
    thumbnail: str | None = None
    song: CatalogSong | None = None   # the catalog song this upload was picked for (gives it its real name + cover)
    preview: bool = False             # just to listen (▶): not into the library


@app.post("/api/songs")
def add_song(body: AddSong, user=Depends(auth.current_user)):
    if body.source not in ("youtube", "bilibili"):
        raise HTTPException(400, "bad source")
    if body.duration and body.duration > se.MAX_DURATION:
        raise HTTPException(400, i18n.tr("Too long to be a song", "太长了，不像是一首歌"))
    r = body.model_dump(exclude={"song", "preview"})
    return lib.add(r, user, body.song.model_dump() if body.song else None, radio=body.preview)


@app.get("/api/songs")
def songs(user=Depends(auth.current_user)):
    return lib.library(user)


def _doc_or_404(sid: str) -> dict:
    """A song Yoinker has, or one the karaoke site downloaded (its audio is on the server, Yoinker never fetched it)."""
    doc = lib.store.get(sid)
    if not doc or not (doc.get("music_status") or lib.store.file(sid, AUDIO) or lib.source_file(doc)):
        raise HTTPException(404, i18n.tr("No such song", "没有这首歌"))
    return doc


class RadioRequest(BaseModel):
    seed: str | None = None   # none: something like a random song from their library
    exclude: list[str] = []


@app.post("/api/radio")
def radio(body: RadioRequest, user=Depends(auth.current_user)):
    """Smart play: the next song, like the seed one. It starts downloading now, so it's ready when it's its turn."""
    try:
        song = lib.recommend(body.seed, body.exclude[-200:], user)
    except Exception as e:
        raise HTTPException(502, i18n.tr(f"Recommendations failed: {e}", f"推荐失败：{e}"))
    if not song:
        raise HTTPException(404, i18n.tr("Nothing to recommend", "没有可推荐的歌"))
    return song


@app.post("/api/clientlog")
async def client_log(req: Request, user=Depends(auth.current_user)):
    """What a phone's audio is doing (play failed, media errors), into the log: iPhone problems can't be seen otherwise."""
    try:
        body = (await req.body())[:2000].decode("utf-8", "replace")
    except Exception:
        body = "?"
    print(f"[client] {user['name']}: {body}", flush=True)
    return {"ok": True}


class Play(BaseModel):
    song_id: str


# ---------- people: pages, friends, playing now ----------

class NowPlaying(BaseModel):
    song_id: str | None = None
    playing: bool = False


@app.post("/api/now")
def now(body: NowPlaying, user=Depends(auth.current_user)):
    """The player says what it's on (song changes, play / pause), for friends' "playing now"."""
    social.set_now(user, body.song_id, body.playing)
    return {"ok": True}


@app.get("/api/users/{name}")
def user_page(name: str, user=Depends(auth.current_user)):
    return social.profile(user, name)


class ProfileSettings(BaseModel):
    bio: str = ""
    show: dict[str, str] = {}


@app.put("/api/profile")
def save_profile(body: ProfileSettings, user=Depends(auth.current_user)):
    return social.save_settings(user["id"], body.bio, body.show)


@app.get("/api/friends")
def friends(user=Depends(auth.current_user)):
    return social.friends(user)


@app.get("/api/people")
def people(q: str = "", user=Depends(auth.current_user)):
    return social.people(user, q)


@app.post("/api/friends/{name}")
def add_friend(name: str, user=Depends(auth.current_user)):
    return {"relation": social.add_friend(user, name)}


@app.delete("/api/friends/{name}")
def remove_friend(name: str, user=Depends(auth.current_user)):
    return {"relation": social.remove_friend(user, name)}


# ---------- 听友群 ----------

class GroupName(BaseModel):
    name: str


class GroupSong(BaseModel):
    song_id: str


class GroupControl(BaseModel):
    action: str
    index: int | None = None
    pos: float | None = None
    from_index: int | None = None


# ---------- classical: composers, works and scores from IMSLP; each person's saved scores ----------

class ScoreSave(BaseModel):
    work: str
    file: str | None = None
    label: str | None = None


@app.get("/api/classical")
def classical_home(req: Request, _=Depends(auth.current_user)):
    return {"composers": classical.featured(i18n.lang_of(req.headers))}


@app.get("/api/classical/search")
def classical_search(q: str, _=Depends(auth.current_user)):
    return classical.search(q)


@app.get("/api/classical/composer")
def classical_composer(name: str, req: Request, _=Depends(auth.current_user)):
    return classical.composer(name, i18n.lang_of(req.headers))


@app.get("/api/classical/genres")
def classical_genres(name: str, _=Depends(auth.current_user)):
    return classical.genres(name)


@app.get("/api/classical/work")
def classical_work(page: str, _=Depends(auth.current_user)):
    return classical.work(page)


@app.get("/api/scores")
def my_scores(user=Depends(auth.current_user)):
    return classical.saved(user)


@app.post("/api/scores")
def save_score(body: ScoreSave, user=Depends(auth.current_user)):
    return classical.save(user, body.work, body.file, body.label)


@app.delete("/api/scores/{sid}")
def unsave_score(sid: int, user=Depends(auth.current_user)):
    classical.unsave(user, sid)
    return {"ok": True}


# ---------- playlists: each person's own ----------

class PlaylistName(BaseModel):
    name: str


class PlaylistSongs(BaseModel):
    ids: list[str]


class PlaylistMove(BaseModel):
    to: int


@app.get("/api/playlists")
def my_playlists(user=Depends(auth.current_user)):
    return playlists.mine(user)


@app.post("/api/playlists")
def new_playlist(body: PlaylistName, user=Depends(auth.current_user)):
    return playlists.create(user, body.name)


@app.get("/api/playlists/{pid}")
def playlist_page(pid: int, user=Depends(auth.current_user)):
    return playlists.songs(user, pid)


@app.put("/api/playlists/{pid}")
def rename_playlist(pid: int, body: PlaylistName, user=Depends(auth.current_user)):
    playlists.rename(user, pid, body.name)
    return {"ok": True}


@app.delete("/api/playlists/{pid}")
def delete_playlist(pid: int, user=Depends(auth.current_user)):
    playlists.delete(user, pid)
    return {"ok": True}


@app.post("/api/playlists/{pid}/songs")
def add_playlist_songs(pid: int, body: PlaylistSongs, user=Depends(auth.current_user)):
    return playlists.add(user, pid, body.ids[:2000])


@app.delete("/api/playlists/{pid}/songs/{row_id}")
def remove_playlist_song(pid: int, row_id: int, user=Depends(auth.current_user)):
    playlists.remove(user, pid, row_id)
    return {"ok": True}


@app.put("/api/playlists/{pid}/songs/{row_id}")
def move_playlist_song(pid: int, row_id: int, body: PlaylistMove, user=Depends(auth.current_user)):
    playlists.move(user, pid, row_id, body.to)
    return {"ok": True}


@app.get("/api/groups")
def my_groups(user=Depends(auth.current_user)):
    return groups.mine(user)


@app.post("/api/groups")
def new_group(body: GroupName, user=Depends(auth.current_user)):
    return groups.create(user, body.name)


@app.get("/api/groups/{gid}")
def group_page(gid: int, user=Depends(auth.current_user)):
    return groups.group(user, gid)


@app.put("/api/groups/{gid}")
def rename_group(gid: int, body: GroupName, user=Depends(auth.current_user)):
    groups.rename(user, gid, body.name)
    return {"ok": True}


@app.post("/api/groups/{gid}/members/{name}")
def add_group_member(gid: int, name: str, user=Depends(auth.current_user)):
    groups.add_member(user, gid, name)
    return {"ok": True}


@app.delete("/api/groups/{gid}/members/{name}")
def remove_group_member(gid: int, name: str, user=Depends(auth.current_user)):
    groups.leave(user, gid, name)
    return {"ok": True}


@app.post("/api/groups/{gid}/songs")
def add_group_song(gid: int, body: GroupSong, user=Depends(auth.current_user)):
    groups.add_song(user, gid, body.song_id)
    return {"ok": True}


@app.delete("/api/groups/{gid}/songs/{row_id}")
def remove_group_song(gid: int, row_id: int, user=Depends(auth.current_user)):
    groups.remove_song(user, gid, row_id)
    return {"ok": True}


@app.get("/api/groups/{gid}/session")
def group_session(gid: int, listen: bool = False, user=Depends(auth.current_user)):
    return groups.session(user, gid, listen)


@app.post("/api/groups/{gid}/session")
def group_control(gid: int, body: GroupControl, user=Depends(auth.current_user)):
    return groups.control(user, gid, body.action, body.index, body.pos, body.from_index)


@app.delete("/api/groups/{gid}/session")
def group_stop_listening(gid: int, user=Depends(auth.current_user)):
    groups.stop_listening(user, gid)
    return {"ok": True}


@app.post("/api/plays")
def played(body: Play, user=Depends(auth.current_user)):
    """The player reports a song as played (after 30 s, or at its end if shorter)."""
    lib.record_play(body.song_id, user)
    return {"ok": True}


@app.get("/api/plays")
def plays(user=Depends(auth.current_user)):
    return lib.history(user)


@app.post("/api/songs/{sid}/keep")
def keep(sid: str, user=Depends(auth.current_user)):
    """A recommended song goes into the library."""
    _doc_or_404(sid)
    return lib.keep(sid, user)


@app.delete("/api/songs/{sid}")
def remove(sid: str, user=Depends(auth.current_user)):
    """Out of this person's library (the download stays: someone else may have it, and adding it back is instant)."""
    lib.disown(sid, user)
    return {"ok": True}


@app.post("/api/songs/{sid}/retry")
def retry(sid: str, _=Depends(auth.current_user)):
    _doc_or_404(sid)
    lib.store.update(sid, music_status="queued", music_progress=0, music_error=None)
    lib.enqueue(sid)
    return {"ok": True}


@app.get("/api/songs/{sid}/audio")
def audio(sid: str, q: str | None = None, _=Depends(auth.current_user)):
    """q: high (as downloaded, ~256 kbps) / normal (128) / low (64): smaller files for saving to a device."""
    _doc_or_404(sid)
    f = lib.audio_at(sid, q if q in lib.QUALITY else None)
    if not f:
        raise HTTPException(404, i18n.tr("Not downloaded yet", "还没下载好"))
    return FileResponse(f, media_type="audio/mp4", headers={"Cache-Control": "private, max-age=86400"})


@app.get("/api/songs/{sid}/download")
def download(sid: str, q: str | None = None, _=Depends(auth.current_user)):
    """The song as a file to keep: tagged with its name, album and cover, named "Artist - Title.m4a"."""
    doc = _doc_or_404(sid)
    if not lib.store.file(sid, AUDIO):
        raise HTTPException(404, i18n.tr("Not downloaded yet", "还没下载好"))
    s = lib.view(doc)
    name = re.sub(r'[\\/:*?"<>|\x00-\x1f]+', " ", f"{s['artist']} - {s['title']}").strip() or sid
    if orig := lib.original(doc):   # someone's own file: give it back exactly as it was imported
        return FileResponse(orig, filename=f"{name[:150]}{orig.suffix}")
    return FileResponse(lib.tagged(sid, q if q in lib.QUALITY else None), media_type="audio/mp4", filename=f"{name[:150]}.m4a")


class SongInfo(BaseModel):
    title: str
    artist: str = ""
    album: str | None = None


@app.put("/api/songs/{sid}/info")
def song_info(sid: str, body: SongInfo, user=Depends(auth.current_user)):
    """Fix a song's name / artist / album (for everyone: there's one copy of each song)."""
    if not body.title.strip():
        raise HTTPException(400, i18n.tr("A song needs a name", "歌名不能为空"))
    try:
        return lib.edit_info(sid, user, body.title, body.artist, body.album)
    except LookupError:
        raise HTTPException(404, i18n.tr("No such song", "没有这首歌"))
    except PermissionError:
        raise HTTPException(403, i18n.tr("Only people who have this song in their library can change it",
                                         "歌库里有这首歌的人才能改它的信息"))


@app.post("/api/songs/{sid}/cover")
def song_cover_upload(sid: str, file: UploadFile = File(...), user=Depends(auth.current_user)):
    try:
        return lib.set_cover(sid, user, file.file)
    except LookupError:
        raise HTTPException(404, i18n.tr("No such song", "没有这首歌"))
    except PermissionError:
        raise HTTPException(403, i18n.tr("Only people who have this song in their library can change it",
                                         "歌库里有这首歌的人才能改它的信息"))
    except subprocess.CalledProcessError:
        raise HTTPException(400, i18n.tr("That isn't a picture this can use", "这张图片用不了"))


@app.get("/api/songs/{sid}/cover")
def cover(sid: str, _=Depends(auth.current_user)):
    _doc_or_404(sid)
    f = lib.store.file(sid, "cover.jpg")
    if not f:
        raise HTTPException(404, "no cover")
    return FileResponse(f, media_type="image/jpeg", headers={"Cache-Control": "private, max-age=86400"})


class LinkImport(BaseModel):
    url: str
    title: str = ""
    artist: str = ""
    album: str = ""


@app.post("/api/songs/link")
def import_link(body: LinkImport, user=Depends(auth.current_user)):
    """Import from a YouTube / Bilibili link, with the song's details as typed (blank = worked out from the video)."""
    try:
        return lib.import_link(body.url, body.model_dump(exclude={"url"}), user)
    except lib.ImportRejected as e:
        raise HTTPException(400, _import_message(e.code))


def _import_message(code: str) -> str:
    return {
        "type": i18n.tr("That isn't a music file this can import", "不支持这种文件"),
        "size": i18n.tr("Files can be at most 100 MB", "文件最大 100 MB"),
        "noaudio": i18n.tr("There's no audio in that file", "这个文件里没有声音"),
        "link": i18n.tr("Only YouTube and Bilibili links work", "只支持 YouTube 和 B站链接"),
        "notfound": i18n.tr("Couldn't open that video", "打不开这个视频"),
        "long": i18n.tr("Too long to be a song", "太长了，不像是一首歌"),
        "bili": i18n.tr("Bilibili changed its site and the downloader can't get through yet (it updates itself daily, so "
                        "this should start working again soon). Try a YouTube link for now",
                        "B站最近改了网站，下载工具暂时进不去（服务器每天会自动更新它，修好后就能用）。先换个 YouTube 链接吧"),
    }[code]


@app.post("/api/migrate/parse")
async def migrate_parse(files: list[UploadFile] = File(...), user=Depends(auth.current_user)):
    """Moving in: a Spotify / Apple Music export (or a playlist file), read into songs to pick from. Nothing added yet."""
    got = [(f.filename or "file", await f.read()) for f in files]
    try:
        r = await asyncio.to_thread(migrate.parse, got, user)
    except Exception as e:
        raise HTTPException(400, i18n.tr(f"Couldn't read that file: {e}", f"读不了这个文件：{e}"))
    if not r["songs"]:
        raise HTTPException(400, i18n.tr("No songs found in that file", "这个文件里没找到歌"))
    return r


class MigrateLink(BaseModel):
    url: str


@app.post("/api/migrate/qq")
async def migrate_qq(body: MigrateLink, user=Depends(auth.current_user)):
    """Moving in from QQ Music: a playlist's share link, read into songs to pick from. Nothing added yet."""
    try:
        found = await asyncio.to_thread(migrate.qq_playlist, body.url)
    except migrate.NotQQ as e:
        raise HTTPException(400, {
            "link": i18n.tr("That isn't a QQ Music link", "这不是 QQ 音乐的链接"),
            "playlist": i18n.tr("Couldn't find a playlist in that link", "这个链接里找不到歌单"),
            "private": i18n.tr("Couldn't open that playlist: is it private? In QQ Music, make it public, then share it again",
                               "打不开这个歌单：是不是设成了私密？在 QQ 音乐里把它设为公开，再分享一次"),
        }[str(e)])
    except Exception as e:
        raise HTTPException(502, i18n.tr(f"QQ Music didn't answer: {e}", f"QQ 音乐没有响应：{e}"))
    if not found:
        raise HTTPException(400, i18n.tr("That playlist is empty", "这个歌单是空的"))
    return await asyncio.to_thread(migrate.rows, found, user)


class MigrateSong(BaseModel):
    title: str
    artist: str
    album: str | None = None
    duration: int | None = None


class MigrateAdd(BaseModel):
    songs: list[MigrateSong]


@app.post("/api/migrate/add")
def migrate_add(body: MigrateAdd, user=Depends(auth.current_user)):
    """The picked songs into the library, one by one in the background (progress: GET /api/migrate)."""
    return migrate.start([s.model_dump() for s in body.songs[:5000]], user)


@app.get("/api/migrate")
def migrate_status(user=Depends(auth.current_user)):
    return migrate.status(user)


@app.post("/api/songs/upload")
def upload(file: UploadFile = File(...), title: str = Form(""), artist: str = Form(""), album: str = Form(""),
           cover: UploadFile | None = File(None), artwork: str = Form(""), user=Depends(auth.current_user)):
    """Import: someone's own music file, with the song's details as they typed them (blank = the file's own tags)."""
    try:
        return lib.import_file(file.file, file.filename or "upload", {"title": title, "artist": artist, "album": album,
                               "artwork": artwork}, cover.file if cover and cover.filename else None, user)
    except lib.ImportRejected as e:
        raise HTTPException(400, _import_message(e.code))


@app.get("/api/songs/{sid}/lyrics")
def lyrics(sid: str, _=Depends(auth.current_user)):
    doc = _doc_or_404(sid)
    f = lib.store.file(sid, "lyrics.json")
    data = json.loads(f.read_text(encoding="utf-8")) if f else {"lines": []}
    data["offset"] = doc.get("lyrics_offset", 0)   # same convention as the karaoke site: line shows at t + offset
    return data


class LyricsOffset(BaseModel):
    offset: float


@app.post("/api/songs/{sid}/lyrics-offset")
def lyrics_offset(sid: str, body: LyricsOffset, _=Depends(auth.current_user)):
    """Lyrics a little early or late: the nudge is saved on the song (karaoke reads the same field)."""
    _doc_or_404(sid)
    off = round(max(-30.0, min(30.0, body.offset)), 2)
    lib.store.update(sid, lyrics_offset=off)
    return {"offset": off}


@app.get("/api/events")
async def events(req: Request, _=Depends(auth.current_user)):
    """Server-sent events: a message whenever the library changes (clients then refetch /api/songs)."""
    async def gen():
        last, idle = None, 0.0
        yield "retry: 2000\n\n"
        while not await req.is_disconnected():
            v = lib.store.version()
            if v != last:
                last, idle = v, 0
                yield f"data: {json.dumps({'version': v})}\n\n"
            else:
                idle += 0.5
                if idle >= 15:
                    idle = 0
                    yield ": ping\n\n"
            await asyncio.sleep(0.5)

    return StreamingResponse(gen(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


# ---------- every artist on the server: their names (鄧麗君 = 邓丽君 = Teresa Teng), learnt in the background ----------

def _learn_artists():
    time.sleep(30)   # after start-up's own work
    while True:
        names = sorted({artists.lead(lib.view(d)["artist"]) for d in lib.on_server()} - {""})
        artists.learn(names, lambda n: pages.artist(n, "en"))
        time.sleep(6 * 3600)


threading.Thread(target=_learn_artists, daemon=True).start()


# ---------- downloads: the Windows app (too big for the web app's own files) ----------

DOWNLOADS = DATA / "downloads"


@app.get("/download/{name}")
def download_file(name: str):
    f = (DOWNLOADS / name).resolve()
    if DOWNLOADS.resolve() not in f.parents or not f.is_file():
        raise HTTPException(404, "Not Found")
    return FileResponse(f, filename=name, media_type="application/octet-stream")


# ---------- web app ----------

if WEB.is_dir():
    app.mount("/assets", StaticFiles(directory=WEB / "assets"), name="assets")

    @app.get("/{path:path}")
    def spa(path: str):
        f = (WEB / path).resolve()
        if path and WEB in f.parents and f.is_file():
            return FileResponse(f)
        return FileResponse(WEB / "index.html", headers={"Cache-Control": "no-cache"})

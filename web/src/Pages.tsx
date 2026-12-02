import { useEffect, useState } from 'react'
import { api, fmtTime, type Album, type Artist, type ArtistSongs, type Lang, type Play, type Song } from './api'
import { t } from './i18n'
import * as I from './icons'
import { useCoverPalette } from './coverColor'
import { type Actions, CatalogRow, QueueButton, SongStatus, SourcePicker, LocalRow } from './Rows'
import { flat, leadArtist } from './text'

// Pages have their own links: / (library), /find, /artist/<slug>, /album/<artist slug>/<album slug>.
// In the app an artist / album is opened by name; the server answers with its slug (pinyin for Chinese
// names) and the address bar switches to that.
export type Page =
  | { kind: 'library'; view?: 'albums' | 'artists' }   // songs when no view
  | { kind: 'admin' }   // everyone, for an admin (not linked anywhere)
  | { kind: 'user'; name: string }   // someone's page: /usr/<name>
  | { kind: 'friends' }
  | { kind: 'groups' }
  | { kind: 'group'; id: number }
  | { kind: 'playlist'; id: number }
  | { kind: 'classical' }                  // the Classical catalog (IMSLP)
  | { kind: 'composer'; name: string }     // IMSLP's name: "Bach, Johann Sebastian"
  | { kind: 'work'; page: string }         // an IMSLP work page
  | { kind: 'scores' }                     // the scores this person keeps
  | { kind: 'search'; q?: string }   // q: run this search when the page opens
  | { kind: 'history' }
  | { kind: 'device' }
  | { kind: 'phone' }   // songs saved on this phone / computer
  | { kind: 'iphone' }  // the whole app as an iPod classic (what iPhones open)
  | { kind: 'audiotest' }   // which ways of playing audio this device allows
  | { kind: 'artist'; key: string }   // slug or name
  | { kind: 'album'; key: string; id?: number }    // "<artist>/<album>": slugs, or names (each part URL-encoded); id: the store's album id

export const artistPage = (name: string): Page => ({ kind: 'artist', key: name })
/** An album's page; with the store's album id when known (exact: the album may be filed under someone else than
 *  the singer whose song links here, like an anime soundtrack under its composer). */
export const albumPage = (artist: string, title: string, id?: number | null): Page =>
  ({ kind: 'album', key: `${encodeURIComponent(artist)}/${encodeURIComponent(title)}`, ...(id ? { id } : {}) })

export function urlFor(p: Page): string {
  switch (p.kind) {
    case 'library': return p.view ? `/${p.view}` : '/'
    case 'admin': return '/admin'
    case 'user': return `/usr/${encodeURIComponent(p.name)}`
    case 'friends': return '/friends'
    case 'groups': return '/groups'
    case 'group': return `/groups/${p.id}`
    case 'playlist': return `/playlists/${p.id}`
    case 'classical': return '/classical'
    case 'composer': return `/classical/composer/${encodeURIComponent(p.name)}`
    case 'work': return `/classical/work/${encodeURIComponent(p.page)}`
    case 'scores': return '/scores'
    case 'search': return p.q ? `/find?${new URLSearchParams({ q: p.q })}` : '/find'
    case 'history': return '/history'
    case 'device': return '/ipod'
    case 'phone': return '/phone'
    case 'iphone': return '/iphone'
    case 'audiotest': return '/audiotest'
    case 'artist': return `/artist/${encodeURIComponent(p.key)}`
    case 'album': return `/album/${p.key}${p.id ? `?id=${p.id}` : ''}`
  }
}

const FULL = 'yoinker.full'   // "1": this phone chose the full site over iPod mode
const isIPhone = () => /iPhone|iPod/.test(navigator.userAgent)
function wantsPod() {
  try { return isIPhone() && localStorage.getItem(FULL) !== '1' } catch { return isIPhone() }
}
/** iPod mode or the full site, remembered on this phone. */
export function preferPod(on: boolean) {
  try { if (on) localStorage.removeItem(FULL); else localStorage.setItem(FULL, '1') } catch { /* private mode */ }
}

export function pageFromUrl(): Page {
  const [kind, a, b] = location.pathname.split('/').filter(Boolean)
  if (kind === 'albums' || kind === 'artists') return { kind: 'library', view: kind }
  if (kind === 'admin') return { kind: 'admin' }
  if (kind === 'usr' && a) return { kind: 'user', name: decodeURIComponent(a) }
  if (kind === 'friends') return { kind: 'friends' }
  if (kind === 'groups' && a && /^\d+$/.test(a)) return { kind: 'group', id: Number(a) }
  if (kind === 'groups') return { kind: 'groups' }
  if (kind === 'classical' && a === 'composer' && b) return { kind: 'composer', name: decodeURIComponent(b) }
  if (kind === 'classical' && a === 'work' && b) return { kind: 'work', page: decodeURIComponent(location.pathname.split('/').slice(3).join('/')) }
  if (kind === 'classical') return { kind: 'classical' }
  if (kind === 'scores') return { kind: 'scores' }
  if (kind === 'playlists' && a && /^\d+$/.test(a)) return { kind: 'playlist', id: Number(a) }
  if (kind === 'find') return { kind: 'search', q: new URLSearchParams(location.search).get('q') || undefined }
  if (kind === 'history') return { kind: 'history' }
  if (kind === 'ipod') return { kind: 'device' }
  if (kind === 'phone') return { kind: 'phone' }
  if (kind === 'iphone') return { kind: 'iphone' }
  if (kind === 'audiotest') return { kind: 'audiotest' }
  if (!kind && wantsPod()) return { kind: 'iphone' }
  if (kind === 'artist' && a) return { kind: 'artist', key: decodeURIComponent(a) }
  if (kind === 'album' && a && b) {
    const id = Number(new URLSearchParams(location.search).get('id')) || undefined
    return { kind: 'album', key: `${a}/${b}`, ...(id ? { id } : {}) }
  }
  return { kind: 'library' }
}

/** Swap the address bar to the canonical slug once the server told us (no new history entry). */
function canonical(p: Page) {
  const url = urlFor(p)
  if (location.pathname !== url) history.replaceState({ ...history.state, page: p }, '', url)
}

type Common = Actions & {
  byId: Map<string, Song>
  library: Song[]
  currentId?: string
  open: (p: Page) => void
}

function useLoad<T>(load: () => Promise<T>, deps: unknown[]) {
  const [data, setData] = useState<T | null>(null)
  const [error, setError] = useState('')
  useEffect(() => {
    let live = true
    setData(null)
    setError('')
    load().then(d => { if (live) setData(d) }).catch(e => { if (live) setError((e as Error).message) })
    return () => { live = false }
  }, deps)
  return { data, error }
}

/** Library songs by this artist (any of a song's credited artists). */
// the artist's songs in the library: by the artist's one name (邓丽君 / Teresa Teng are 鄧麗君), or credited by name
const byArtist = (songs: Song[], name: string) => flat(name).length > 0 ? songs.filter(s =>
  (s.artist_main && flat(s.artist_main) === flat(name)) || flat(s.artist).includes(flat(name))) : []

/** Every song the artist has in the stores, a toggle per language (鄧麗君: 国语 / 日语 / 粤语 / English / 台语). */
function SongsByLanguage({ pageKey, byId, currentId, open, actions }: {
  pageKey: string; byId: Map<string, Song>; currentId?: string; open: (p: Page) => void; actions: Actions
}) {
  const [on, setOn] = useState<Set<Lang>>(new Set())   // empty: every language
  const [data, setData] = useState<ArtistSongs | null>(null)
  const [more, setMore] = useState<ArtistSongs['songs']>([])
  const [busy, setBusy] = useState(false)
  const [added, setAdded] = useState<Record<string, string>>({})
  const [picker, setPicker] = useState<string | null>(null)
  const langs = [...on]
  useEffect(() => {
    let live = true
    setBusy(true)
    api.artistSongs(pageKey, langs, 0).then(d => { if (live) { setData(d); setMore([]) } }).catch(() => {}).finally(() => live && setBusy(false))
    return () => { live = false }
  }, [pageKey, langs.sort().join()])
  if (!data || !Object.keys(data.langs).length) return null
  const shown = [...data.songs, ...more]
  const all = Object.values(data.langs).reduce((n, x) => n + (x || 0), 0)
  const toggle = (l: Lang) => setOn(s => { const n = new Set(s); if (n.has(l)) n.delete(l); else n.add(l); return n })
  async function loadMore() {
    setBusy(true)
    try { const d = await api.artistSongs(pageKey, langs, shown.length); setMore(m => [...m, ...d.songs]) } catch { /* keep what's there */ }
    setBusy(false)
  }
  return (
    <section className="by-language">
      <h2 className="section-title">{t('allSongs')}</h2>
      {Object.keys(data.langs).length > 1 && (
        <div className="chips lang-chips">
          <button className={'pill' + (on.size === 0 ? ' pressed' : '')} onClick={() => setOn(new Set())}>{t('lang_all')} <span className="muted">{all}</span></button>
          {(Object.entries(data.langs) as [Lang, number][]).map(([l, n]) => (
            <button key={l} className={'pill' + (on.has(l) ? ' pressed' : '')} onClick={() => toggle(l)}>{t(`lang_${l}`)} <span className="muted">{n}</span></button>
          ))}
        </div>
      )}
      <div className="results">
        {shown.map((r, i) => (
          <CatalogRow key={r.key + r.lang} song={r} odd={i % 2 === 1} lib={byId.get(added[r.key] || r.song_id || '')} openPage={open} compact={false}
            currentId={currentId} open={picker === r.key} onToggle={() => setPicker(picker === r.key ? null : r.key)}
            onAdded={s => { setAdded(x => ({ ...x, [r.key]: s.id })); setPicker(null) }} {...actions} />
        ))}
      </div>
      {shown.length < data.total && (
        <button className="pill find-more" disabled={busy} onClick={loadMore}>{busy ? '…' : t('moreSongs', { n: data.total - shown.length })}</button>
      )}
    </section>
  )
}

export function ArtistPage({ pageKey, byId, library, currentId, open, onSong, ...actions }: Common & {
  pageKey: string; onSong: (s: Song) => void
}) {
  const [shuffling, setShuffling] = useState(false)
  const [version, setVersion] = useState(0)   // bumps after someone uploads a picture
  const { data: a, error } = useLoad<Artist>(() => api.artist(pageKey), [pageKey, version])
  const [editing, setEditing] = useState(false)
  const [added, setAdded] = useState<Record<string, string>>({})
  const [more, setMore] = useState(false)
  const [picker, setPicker] = useState<string | null>(null)

  useEffect(() => { if (a?.slug) canonical({ kind: 'artist', key: a.slug }) }, [a?.slug])

  if (error) return <p className="error pad">{error}</p>
  if (!a) return <p className="muted pad">{t('loading')}</p>
  const mine = byArtist(library, a.name).filter(s => s.status === 'ready')
  // 随机播放: the artist's top songs in a random order; the first plays as soon as it's there, the rest queue up
  // behind it as they're fetched
  async function shuffleTop() {
    const order = [...a!.top].sort(() => Math.random() - 0.5)
    setShuffling(true)
    let started = false
    for (const r of order.slice(0, 12)) {
      try {
        if (!started) { await actions.preview(r); started = true; continue }
        const s = await api.preview(r)
        onSong(s)
        actions.enqueue(s.id)
      } catch { /* no source for this one: on to the next */ }
    }
    setShuffling(false)
  }
  // their songs others added to the server (all an artist the store hardly knows may have)
  const local = (a.local ?? []).filter(s => !mine.some(m => m.id === s.id))
  const albums = a.albums.filter(x => !x.single)
  const singles = a.albums.filter(x => x.single)

  return (
    <div className="page artist-page">
      <header className="hero" style={a.background ? { backgroundImage: `url("${a.background}")` } : undefined}>
        <div className="hero-shade" />
        {a.photo ? <img className="avatar-big" src={a.photo} alt="" /> : <div className="avatar-big blank"><I.Library size={40} /></div>}
        <div className="hero-text">
          {a.logo ? <img className="logo" src={a.logo} alt={a.name} />
            : <h1 className="wordmark">{a.name}</h1>}   {/* no logo anywhere: the name set as one */}
          <p>{[a.genre, a.formed && t('formed', { y: a.formed })].filter(Boolean).join(' · ')}</p>
          <div className="hero-buttons">
            {mine.length > 0 && (
              <button className="blue" onClick={() => actions.play(mine.map(s => s.id))}><I.Play size={12} /> {t('playArtist', { n: mine.length })}</button>
            )}
            {a.top.length > 0 && (
              <button onClick={shuffleTop} disabled={shuffling} title={t('shuffleArtistHint')}>
                <I.Shuffle size={12} /> {shuffling ? t('preparing') : t('shuffleArtist')}</button>
            )}
          </div>
        </div>
        <button className="edit-pics" onClick={() => setEditing(!editing)} title={t('editPictures')}>✎</button>
        {editing && (
          <div className="pics-menu">
            {(['logo', 'photo', 'background'] as const).map(kind => (
              <label key={kind} className="filepick">
                {t(`pic_${kind}`)}
                <input type="file" accept="image/png,image/jpeg,image/webp,image/gif,image/svg+xml" onChange={async e => {
                  const f = e.target.files?.[0]
                  if (!f) return
                  try { await api.artistMedia(a.name, kind, f); setVersion(v => v + 1); setEditing(false) }
                  catch (err) { alert((err as Error).message) }
                }} />
              </label>
            ))}
          </div>
        )}
      </header>

      {a.bio && (
        <section className="bio">
          <p className={more ? '' : 'clamp'}>{a.bio}</p>
          <button className="link" onClick={() => setMore(!more)}>{more ? t('less') : t('more')}</button>
        </section>
      )}

      {mine.length > 0 && (
        <section>
          <h2 className="section-title">{t('inLibrary')}</h2>
          <div className="results">
            {mine.map((s, i) => (
              <div key={s.id} className={'result' + (i % 2 ? ' odd' : '') + (s.id === currentId ? ' now' : '')}
                onDoubleClick={() => actions.play(mine.map(x => x.id), i)}>
                {s.thumbnail ? <img className="art" src={s.thumbnail} alt="" loading="lazy" /> : <div className="art" />}
                <div className="result-text">
                  <span className="name">{s.title}</span>
                  <span className="sub">
                    {s.album && <a onClick={() => open(albumPage(s.artist, s.album!, s.album_id))}>{s.album}</a>} · {fmtTime(s.duration)}
                  </span>
                </div>
                <button className="pill" onClick={() => actions.play(mine.map(x => x.id), i)}><I.Play size={11} /> {t('play')}</button>
              </div>
            ))}
          </div>
        </section>
      )}

      {local.length > 0 && (
        <section>
          <h2 className="section-title">{t('onServerTitle')}</h2>
          <div className="results">
            {local.map((s, i) => (
              <LocalRow key={s.id} song={s} inLibrary={!s.radio} odd={i % 2 === 1} currentId={currentId}
                onPlay={() => { local.forEach(onSong); actions.play(local.map(x => x.id), i) }} onAdded={onSong}
                onQueue={how => { onSong(s); (how === 'next' ? actions.playNext : actions.enqueue)(s.id) }} />
            ))}
          </div>
        </section>
      )}

      {a.top.length > 0 && (
        <section>
          <h2 className="section-title">{t('topSongs')}</h2>
          <div className="results">
            {a.top.map((r, i) => (
              <CatalogRow key={r.key} song={r} odd={i % 2 === 1} lib={byId.get(added[r.key] || r.song_id || '')} openPage={open}
                currentId={currentId} open={picker === r.key} onToggle={() => setPicker(picker === r.key ? null : r.key)}
                onAdded={s => { setAdded(x => ({ ...x, [r.key]: s.id })); setPicker(null) }} {...actions} />
            ))}
          </div>
        </section>
      )}

      <SongsByLanguage pageKey={pageKey} byId={byId} currentId={currentId} open={open} actions={actions} />

      {[[t('albums'), albums], [t('singlesEps'), singles]].map(([title, list]) => (list as typeof albums).length > 0 && (
        <section key={title as string}>
          <h2 className="section-title">{title as string}</h2>
          <div className="covers">
            {(list as typeof albums).map(x => (
              <button key={x.title} className="cover-tile" onClick={() => open(albumPage(x.artist, x.title, x.id))}>
                {x.artwork ? <img src={x.artwork} alt="" loading="lazy" /> : <span className="art" />}
                <span className="name">{x.title}</span>
                <span className="sub">{x.year}</span>
              </button>
            ))}
          </div>
        </section>
      ))}
    </div>
  )
}

/** iTunes 11's album view: the page takes the cover's colour; the tracks are a plain numbered list beside it. */
/** A file's name as a track's: "03 - 黄超 - 吕家小酌.mp3" -> "吕家小酌" (and its number, 3). */
function fileTrack(name: string): { no: number | null; title: string } {
  let stem = name.replace(/\.[^.]+$/, '').trim()
  const m = stem.match(/^(?:(?:cd|disc)\s*\d+\s*[-_.]\s*)?(\d{1,3})(?:\s*[-_.、)]\s*|\s+)(.+)$/i)
  const no = m ? Number(m[1]) : null
  if (m) stem = m[2]
  const parts = stem.split(/\s+[-–—]\s+/)
  return { no, title: parts.length > 1 ? parts[parts.length - 1] : stem }
}

export function AlbumPage({ pageKey, albumId, byId, currentId, open, onSong, ...actions }: Common & { pageKey: string; albumId?: number; onSong: (s: Song) => void }) {
  const { data: al, error } = useLoad<Album>(() => api.album(pageKey, albumId), [pageKey, albumId])
  const [added, setAdded] = useState<Record<string, string>>({})
  const [picker, setPicker] = useState<string | null>(null)
  const [busy, setBusy] = useState<string | null>(null)
  const [more, setMore] = useState(false)
  const [note, setNote] = useState('')
  const [filling, setFilling] = useState<{ done: number; total: number; missed: string[] } | null>(null)   // your own files going in
  const pal = useCoverPalette(al?.artwork)

  useEffect(() => { if (al?.slug) canonical({ kind: 'album', key: al.slug }) }, [al?.slug])

  if (error) return <p className="error pad">{error}</p>
  if (!al) return <p className="muted pad">{t('loading')}</p>
  const lib = (r: Album['tracks'][number]) => byId.get(added[r.key] || r.song_id || '')
  const playable = al.tracks.map(lib).filter((s): s is Song => !!s && s.status === 'ready')
  const minutes = Math.round(al.tracks.reduce((n, x) => n + (x.duration || 0), 0) / 60)
  // from a track to the album's end; tracks not in the library come as they're fetched
  const playFrom = (i: number) => {
    if (!actions.playAlbum) return
    actions.playAlbum(al.tracks.map(r => { const s = lib(r); return { track: r, id: s?.status === 'ready' ? s.id : undefined } }), i)
  }
  const discs = new Set(al.tracks.map(r => r.disc || 1)).size > 1

  async function quick(r: Album['tracks'][number]) {
    setBusy(r.key)
    try { const song = await api.quick(r); setAdded(x => ({ ...x, [r.key]: song.id })) } catch (e) { alert((e as Error).message) }
    setBusy(null)
  }
  // your own files for the tracks no upload was found for (a NetEase album: the score of a film...): each one named
  // after its track, with the album's cover
  async function importFor(r: Album['tracks'][number], file: File) {
    const s = await api.upload(file, { title: r.title, artist: r.artist, album: al!.title, artwork: al!.artwork || undefined }, null, () => {})
    onSong(s)
    setAdded(x => ({ ...x, [r.key]: s.id }))
  }
  async function fillIn(files: FileList | null) {
    if (!files?.length) return
    const tracks = al!.tracks
    const used = new Set<string>()
    const plan: [Album['tracks'][number], File][] = []
    const missed: string[] = []
    for (const f of [...files]) {
      const { no, title } = fileTrack(f.name)
      const name = flat(title)
      const r = tracks.find(x => !used.has(x.key) && name && (flat(x.title) === name))
        ?? tracks.find(x => !used.has(x.key) && name.length > 1 && (flat(x.title).includes(name) || name.includes(flat(x.title))))
        ?? (no ? tracks.find(x => !used.has(x.key) && x.track === no && (x.disc || 1) === 1) : undefined)
      if (r) { used.add(r.key); plan.push([r, f]) } else missed.push(f.name)
    }
    setFilling({ done: 0, total: plan.length, missed })
    for (const [r, f] of plan) {
      try { await importFor(r, f) } catch (e) { missed.push(`${f.name}: ${(e as Error).message}`) }
      setFilling(x => x && { ...x, done: x.done + 1, missed: [...missed] })
    }
  }
  async function addAll() {
    try { const { queued } = await api.addAlbum(al!.slug, al!.id); setNote(t('albumAdding', { n: queued })) } catch (e) { alert((e as Error).message) }
  }

  return (
    <div className={'page ialbum' + (pal.dark ? ' on-dark' : ' on-light')}
      style={{ '--ia-bg': pal.bg, '--ia-fg': pal.fg, '--ia-fg2': pal.fg2 } as React.CSSProperties}>
      <div className="ia-cover">
        {al.artwork ? <img src={al.artwork} alt="" /> : <div className="ia-blank">♫</div>}
      </div>
      <div className="ia-main">
        <h1>{al.title}</h1>
        <p className="ia-meta">
          <a onClick={() => open(artistPage(al.artist))}>{al.artist}</a>
          {' · '}{[al.genre, al.year].filter(Boolean).join(' · ')}
        </p>
        <p className="ia-meta">{t('albumStats', { n: al.tracks.length, m: minutes })}</p>
        <div className="ia-buttons">
          <button onClick={() => playFrom(0)} title={playable.length < al.tracks.length ? t('playAlbumHint') : undefined}>
            <I.Play size={11} /> {playable.length === al.tracks.length ? t('playAlbum', { n: playable.length }) : t('play')}
          </button>
          <button onClick={() => actions.playAlbum?.(al.tracks.map(r => { const s = lib(r); return { track: r, id: s?.status === 'ready' ? s.id : undefined } }), 0, al.title)}
            title={t('shuffleAlbumHint')}>
            <I.Shuffle size={11} /> {t('shuffle')}
          </button>
          {playable.length < al.tracks.length && (
            <button onClick={addAll}><I.Plus size={11} /> {t('addAlbum')}</button>
          )}
          {playable.length < al.tracks.length && (
            <label className="filepick ia-fill" title={t('fillInHint')}>
              <I.Upload size={11} /> {t('fillIn')}
              <input type="file" multiple accept="audio/*,.mp3,.m4a,.aac,.flac,.wav,.ogg,.opus,.ape,.wv,.aif,.aiff"
                onChange={e => { fillIn(e.target.files); e.target.value = '' }} />
            </label>
          )}
        </div>
        {al.source === 'netease' && <p className="ia-meta ia-source">{t('neteaseAlbum')}</p>}
        {filling && (
          <p className="ia-meta">
            {filling.done < filling.total ? t('fillingIn', { done: filling.done, total: filling.total }) : t('filledIn', { n: filling.total })}
            {filling.missed.length > 0 && <> · {t('fillMissed', { n: filling.missed.length })} <span className="ia-missed">{filling.missed.join(', ')}</span></>}
          </p>
        )}
        {note && <p className="ia-meta">{note}</p>}

        <ol className="ia-tracks">
          {al.tracks.map((r, i) => {
            const song = lib(r)
            const ok = song?.status === 'ready'
            const showDisc = discs && (i === 0 || (al.tracks[i - 1].disc || 1) !== (r.disc || 1))
            return [
              showDisc && <li key={`d${r.disc}`} className="ia-disc">{t('disc', { n: r.disc || 1 })}</li>,
              <li key={r.key + i} className={'ia-track' + (song && song.id === currentId ? ' now' : '') + (song ? ' have' : '')}
                onDoubleClick={() => playFrom(i)}>
                <span className="ia-no">{song && song.id === currentId ? <I.Volume size={12} /> : r.track}</span>
                <span className="ia-name">
                  {r.title}
                  {flat(leadArtist(r.artist)) !== flat(leadArtist(al.artist)) && <em> — {r.artist}</em>}
                  {song && !ok && <span className="ia-status"><SongStatus song={song} /></span>}
                </span>
                <span className="ia-time">{fmtTime(r.duration)}</span>
                <span className="ia-act">
                  {/* white ▶: on the server already; blue: fetched first (just to listen) */}
                  <button className={'ia-link' + (ok || r.instant ? '' : ' fetch')} disabled={busy === `p${r.key}`}
                    onClick={() => playFrom(i)} title={ok || r.instant ? t('playHint') : t('previewHint')}>
                    {busy === `p${r.key}` ? '…' : <><I.Play size={9} /> {t('play')}</>}
                  </button>
                  <QueueButton cls="ia-link" run={how => (ok ? (how === 'next' ? actions.playNext : actions.enqueue)(song!.id) : actions.preview(r, how))} />
                  {song ? <span className="ia-have" title={t('inLibraryHint')}>✓</span>
                    : <button className="ia-link" onClick={() => quick(r)} disabled={busy === r.key} title={t('addToLibrary')}>
                      {busy === r.key ? '…' : <><I.Plus size={9} /> {t('addToLibrary')}</>}
                    </button>}
                  <button className="ia-link" onClick={() => setPicker(picker === r.key ? null : r.key)} title={t('pickSource')}>⋯</button>
                  {!song && (
                    <label className="ia-link filepick" title={t('importForTrack')}>
                      <I.Upload size={9} />
                      <input type="file" accept="audio/*,.mp3,.m4a,.aac,.flac,.wav,.ogg,.opus,.ape,.wv,.aif,.aiff" onChange={e => {
                        const f = e.target.files?.[0]
                        e.target.value = ''
                        if (!f) return
                        setBusy(`f${r.key}`)
                        importFor(r, f).catch(err => alert((err as Error).message)).finally(() => setBusy(null))
                      }} />
                    </label>
                  )}
                </span>
              </li>,
              picker === r.key && (
                <li key={`p${r.key}`} className="ia-picker">
                  <SourcePicker song={r} onAdded={x => { setAdded(a => ({ ...a, [r.key]: x.id })); setPicker(null) }} />
                </li>
              ),
            ]
          })}
        </ol>

        {al.description && (
          <div className="ia-notes">
            <p className={more ? '' : 'clamp'}>{al.description}</p>
            <button className="ia-link" onClick={() => setMore(!more)}>{more ? t('less') : t('more')}</button>
          </div>
        )}
        {al.copyright && <p className="ia-copy">{al.copyright}</p>}
      </div>
    </div>
  )
}

/** What this person played, newest first; songs smart play brought are marked (and may be gone by now). */
export function HistoryPage({ currentId, open, play, onSong }: Common & { onSong: (s: Song) => void }) {
  const [version, setVersion] = useState(0)
  const { data: rows, error } = useLoad<Play[]>(() => api.history(), [version])
  const [busy, setBusy] = useState<string | null>(null)

  if (error) return <p className="error pad">{error}</p>
  if (!rows) return <p className="muted pad">{t('loading')}</p>
  if (!rows.length) return <div className="empty"><p>{t('historyEmpty')}</p></div>

  const start = (r: Play) => { if (r.song) { onSong(r.song); play([r.song.id]) } }
  async function getBack(r: Play) {   // a deleted smart-play song: download it again, into the library
    if (!r.url || (r.source !== 'youtube' && r.source !== 'bilibili')) return
    setBusy(r.song_id)
    try {
      await api.add({ source: r.source, id: r.song_id.replace(/^(yt|bili)-/, ''), url: r.url, title: r.title, channel: r.artist,
        album: r.album, duration: 0, views: null, thumbnail: r.thumbnail || '', tags: [], fit: 0 },
        { title: r.title, artist: r.artist, album: r.album || '', duration: null, artwork: r.thumbnail || '' })
      setVersion(v => v + 1)
    } catch (e) { alert((e as Error).message) }
    setBusy(null)
  }

  return (
    <div className="page">
      <div className="listbar"><b className="listbar-title">{t('history')}</b></div>
      <table className="songlist history">
        <thead>
          <tr>
            <th className="c-now" />
            <th className="c-played">{t('colPlayed')}</th>
            <th>{t('colName')}</th>
            <th className="c-artist">{t('colArtist')}</th>
            <th className="c-album">{t('colAlbum')}</th>
            <th className="c-act" />
          </tr>
        </thead>
        <tbody>
          {rows.map((r, i) => (
            <tr key={i} className={(r.available ? '' : 'pending') + (r.radio ? ' radio-row' : '')} onDoubleClick={() => r.available && start(r)}>
              <td className="c-now">{r.song_id === currentId && <I.Volume size={13} />}</td>
              <td className="c-played">{new Date(r.played_at * 1000).toLocaleString(undefined, { month: 'numeric', day: 'numeric', hour: '2-digit', minute: '2-digit' })}</td>
              <td className="c-name">
                <span className="name">{r.title}</span>
                {r.radio && <span className="tag smart">{t('smartPick')}</span>}
                {!r.available && <span className="tag">{t('gone')}</span>}
                <span className="sub">{r.artist}</span>
              </td>
              <td className="c-artist"><a onClick={() => open(artistPage(leadArtist(r.artist)))}>{r.artist}</a></td>
              <td className="c-album">{r.album && <a onClick={() => open(albumPage(r.artist, r.album!))}>{r.album}</a>}</td>
              <td className="c-act">
                {r.available
                  ? <button className="mini" onClick={() => start(r)} title={t('play')}><I.Play size={11} /></button>
                  : r.url && <button className="pill" disabled={busy === r.song_id} onClick={() => getBack(r)}>{t('getBack')}</button>}
                {r.available && r.radio && !r.in_library && r.song && (
                  <button className="mini" title={t('keep')} onClick={() => api.keep(r.song_id).then(s => { onSong(s); setVersion(v => v + 1) })}>
                    <I.Heart size={12} />
                  </button>
                )}
              </td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  )
}

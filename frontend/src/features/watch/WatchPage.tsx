// PS-6 · Watch Party: one screen, the whole squad. The Shell keeps this page
// mounted once the party starts (a moved iframe reloads, a detached <video>
// pauses), so leaving /watch keeps the video and the call going; the Watch bar
// brings you back.
import { useEffect, useRef, useState, type FormEvent } from 'react'
import { Link, useLocation, useNavigate } from 'react-router-dom'
import { useTitle } from '../../app/title'
import { Icon } from '../../components/Icon'
import { toast } from '../../components/toast'
import { ErrorStrip } from '../../components/states'
import { useDesktop } from '../../lib/media'
import { RingSheet } from '../../components/RingSheet'
import { loginUrl } from '../../lib/session'
import { Library, useMoviesOff } from './Library'
import { Orbs } from './Orbs'
import { Chat, PresencePill, ReactionsTray, Roster } from './Social'
import { Stage, usePlayerKeys } from './Stage'
import { PrivateBar } from './Private'
export { OrbPosControl } from './Settings'
import {
  attachLayout, canCall, canPopOut, clearVideo, popOut, exitFs, joinCall, leave, openParty, rejoin, setTitle, setVideo, start, useWatch, videoLabel, type WatchState,
  companionPlay, companionSkip, expectCompanion, flipCam, hearCallHere, roomTime, startCompanion, toggleMute, toggleVideo, watchHere,
} from './session'
import { fmtTime } from '../../lib/watch'
import { sharedLink } from '../share/SharePage'
import { HelpLink } from '../../components/HelpLink'

export function WatchPage({ visible }: { visible: boolean }) {
  const s = useWatch()
  const desktop = useDesktop()
  const [rxOpen, setRxOpen] = useState(false)
  const moviesOff = useMoviesOff()
  const [slot, setSlot] = useState<HTMLDivElement | null>(null)
  useEffect(() => { if (visible) start() }, [visible])
  // From the Watch home's "Use as companion": start it as soon as the party finds the TV.
  const loc = useLocation()
  const nav = useNavigate()
  const wantComp = useRef(false)
  useEffect(() => {
    if (!visible || !new URLSearchParams(loc.search).has('companion')) return
    wantComp.current = true
    expectCompanion()
    nav({ pathname: loc.pathname, search: '' }, { replace: true })
  }, [visible, loc.search]) // eslint-disable-line react-hooks/exhaustive-deps
  useEffect(() => {
    if (!wantComp.current || s.status !== 'live' || !s.myTv || s.companion) return
    wantComp.current = false
    void startCompanion()
  }, [s.status, s.myTv, s.companion])
  // Fullscreen belongs to this page; navigating away ends it.
  useEffect(() => { if (!visible) exitFs() }, [visible])
  usePlayerKeys(visible, setRxOpen)

  // Fullscreen has no room outside the video: the cameras always float on it, like the classic player.
  const pos = s.fs && (s.orbPos === 'top' || s.orbPos === 'bottom') ? 'overBottom' : s.orbPos
  const onVideo = { over: 'side', overTop: 'top', overBottom: 'bottom' } as const
  const over = pos in onVideo ? <Orbs variant={onVideo[pos as keyof typeof onVideo]} /> : null
  return (
    <div className="page watch-page" data-hidden={!visible} inert={!visible} aria-hidden={!visible || undefined}>
      {visible && <WatchTitle />}
      <div className="wp-head">
        {!moviesOff && <Link className="btn btn-ghost wp-movies" to="/watch" aria-label="Back to Movies"><Icon name="left" />Movies</Link>}
        <h1 className="page-h1" tabIndex={-1}>{s.priv ? 'Private party' : 'Watch Party'}<HelpLink id="watch" /></h1>
        <PresencePill s={s} />
        <Roster s={s} max={desktop ? 8 : 4} />
        {s.active && s.status !== 'idle' && (
          <button type="button" className="btn btn-secondary wp-leave" onClick={leave}><Icon name="signout" />Leave party</button>
        )}
      </div>
      <StatusBanner s={s} />
      <PrivateBar s={s} />
      {s.myTv && !s.companion && s.status === 'live' && <CompanionOffer s={s} />}
      {s.quiet && !s.companion && (
        <div className="banner" role="status">
          <span style={{ fontWeight: 700 }}>You're in the party on another device too, so this one stays quiet.</span>
          <button type="button" className="btn btn-secondary" onClick={hearCallHere}>Hear the call here</button>
        </div>
      )}
      <div className="wp-layout">
        {s.companion && <Companion s={s} />}
        {/* Hidden, not unmounted, in companion mode: the page keeps one <video> for good. */}
        <div className="wp-main" hidden={!!s.companion}>
          <div className="wp-screen" ref={attachLayout} data-fs={s.fs} data-orbs={s.orbPos}>
            {pos === 'top' && <Orbs variant="strip" />}
            <Stage over={over} rxOpen={rxOpen} setRxOpen={setRxOpen} slot={desktop ? null : slot} />
            {pos === 'bottom' && <Orbs variant="strip" />}
          </div>
          {/* A phone's player is too short for the ⚙ panel: outside fullscreen it opens here. */}
          {!desktop && <div ref={setSlot} className="wp-set-slot" />}
          <VideoForm s={s} />
          <CallRow s={s} />
        </div>
        <aside className="wp-side" aria-label="Reactions and chat">
          <ReactionsTray disabled={s.status !== 'live'} />
          <Chat />
        </aside>
      </div>
      <Library />
    </div>
  )
}

function WatchTitle() {
  useTitle('Watch')
  return null
}

function StatusBanner({ s }: { s: WatchState }) {
  switch (s.status) {
    case 'failed':
    case 'unavailable':
      return <ErrorStrip text={s.status === 'failed' && s.error ? s.error : 'Watch Party server unreachable'} onRetry={rejoin} />
    case 'forbidden':
      return (
        <div className="banner" role="alert">
          <span style={{ fontWeight: 700 }}>Link your PSN account to join</span>
          <Link className="btn btn-secondary" to="/portal">Link PSN</Link>
        </div>
      )
    case 'kicked':
      return (
        <div className="banner" role="alert">
          <span style={{ fontWeight: 700 }}>A moderator removed you from the party.</span>
          <button type="button" className="btn btn-secondary" onClick={rejoin}>Join again</button>
        </div>
      )
    case 'signin':
      return (
        <div className="banner" role="alert">
          <span style={{ fontWeight: 700 }}>Sign in to rejoin</span>
          <a className="btn btn-secondary" href={loginUrl()}>Sign in</a>
        </div>
      )
    case 'ended':
      return (
        <div className="banner" role="alert">
          <span style={{ fontWeight: 700 }}>{s.error || 'This private party has ended.'}</span>
          <button type="button" className="btn btn-secondary" onClick={() => openParty('')}>Go to the clan party</button>
        </div>
      )
    case 'idle':
      return (
        <div className="banner" role="status">
          <span style={{ fontWeight: 700 }}>You left the watch party.</span>
          <button type="button" className="btn btn-secondary" onClick={rejoin}>Join again</button>
        </div>
      )
    default:
      return null
  }
}

function VideoForm({ s }: { s: WatchState }) {
  const [url, setUrl] = useState('')
  const urlRef = useRef<HTMLInputElement>(null)
  const live = s.status === 'live'
  const wait = useCountdown(s.extractUntil)
  // Nothing on and we're in: put the cursor where the link goes (desktop only — on a
  // phone it would pop the keyboard over the video).
  const desktop = useDesktop()
  useEffect(() => { if (live && !s.video && desktop) urlRef.current?.focus({ preventScroll: true }) }, [live, s.video, desktop])
  // "Paste a link" on the Movies home lands here with ?paste=1, and the Android app's
  // Share → CRCMZ with ?url= / ?text= (a YouTube or video link shared from another app):
  // go straight to the box, with the shared link already in it.
  const loc = useLocation()
  const navigate = useNavigate()
  // A video sent on by the share screen plays as soon as the party is connected.
  const autoPlay = useRef('')
  useEffect(() => {
    if (!live || !autoPlay.current) return
    const u = autoPlay.current
    autoPlay.current = ''
    void setVideo(u).then((ok) => { if (ok) setUrl('') })
  }, [live])
  useEffect(() => {
    const q = new URLSearchParams(loc.search)
    if (!/^\/watch\/party/.test(loc.pathname) || !['paste', 'url', 'text'].some((k) => q.has(k))) return
    const shared = sharedLink(q.get('url'), q.get('text'))
    // Older Android apps send every share here. Anything shared (not pasted, not sent on
    // by the share screen with go=1) goes to the share screen first: a song to Slap, a
    // film's page to the movie lookup, a video back here to play.
    if (shared && !q.has('paste') && !q.has('go')) { navigate(`/share?${q}`, { replace: true }); return }
    if (shared) setUrl(shared)
    if (shared && q.has('go')) autoPlay.current = shared
    navigate({ pathname: loc.pathname, search: '' }, { replace: true })
    const t = window.setTimeout(() => {
      urlRef.current?.scrollIntoView({ block: 'center' })
      urlRef.current?.focus({ preventScroll: true })
    }, 250)
    return () => window.clearTimeout(t)
  }, [loc.pathname, loc.search, navigate])
  async function submit(e: FormEvent) {
    e.preventDefault()
    if (wait) return
    if (await setVideo(url)) setUrl('')
  }
  return (
    <form className="glass wp-form" onSubmit={submit} aria-labelledby="wp-form-h">
      <h2 className="section-h2" id="wp-form-h">What are we watching?</h2>
      <div>
        <label className="field-label" htmlFor="wp-title">Title <span className="dim">(optional)</span></label>
        <input id="wp-title" className="input" value={s.title} maxLength={200} placeholder={videoLabel(true) || 'Movie night'} onChange={(e) => setTitle(e.target.value)} autoComplete="off" />
      </div>
      <div>
        <label className="field-label" htmlFor="wp-url">Video link</label>
        <div className="wp-url-row">
          <input
            id="wp-url" ref={urlRef} className="input" type="url" inputMode="url" value={url} placeholder="https://…" autoComplete="off"
            disabled={!live} aria-invalid={!!s.error || undefined} aria-describedby={s.error ? 'wp-url-err' : 'wp-url-hint'}
            onChange={(e) => setUrl(e.target.value)}
          />
          <button type="submit" className="btn btn-primary" disabled={!live || !url.trim() || s.extracting || wait > 0}>
            <Icon name="play" />{s.extracting ? 'Finding…' : wait ? `Wait ${wait}s` : 'Play'}
          </button>
          {s.video && <button type="button" className="btn btn-secondary" onClick={clearVideo} disabled={!live}><Icon name="close" />Clear</button>}
        </div>
        {s.error
          ? <p className="field-err" id="wp-url-err" role="alert">{s.error}</p>
          : <p className="field-hint" id="wp-url-hint">{live ? 'YouTube, a video file, or a page with a video on it. Everyone sees it at once.' : 'Connecting to the party…'}</p>}
      </div>
    </form>
  )
}

function useCountdown(until: number): number {
  const [now, setNow] = useState(() => Date.now())
  useEffect(() => {
    if (until <= Date.now()) return
    const t = window.setInterval(() => { setNow(Date.now()); if (Date.now() >= until) window.clearInterval(t) }, 500)
    return () => window.clearInterval(t)
  }, [until])
  return Math.max(0, Math.ceil((until - now) / 1000))
}

function CallRow({ s }: { s: WatchState }) {
  const live = s.status === 'live'
  const c = s.call
  const [ringing, setRinging] = useState(false)
  return (
    <section className="glass wp-actions" aria-label="Call">
      <div className="wp-action-row">
        {!c.on && (
          <button type="button" className="btn btn-primary" disabled={!live || c.busy || !canCall()} onClick={() => void joinCall()}>
            <Icon name="cam" />{c.busy ? 'Starting…' : 'Join with camera'}
          </button>
        )}
        {/* A private party isn't for the whole squad: its way in is the link (above). */}
        {!s.priv && (
          <>
            <button
              type="button" className="btn btn-secondary" disabled={!live} aria-haspopup="dialog" title="Ring everyone, or one person, into the Watch Party"
              onClick={() => setRinging(true)}
            >
              <Icon name="phone" />Ring
            </button>
            <RingSheet kind="watch" open={ringing} onOpenChange={setRinging} />
          </>
        )}
        {canPopOut(s) && (
          <button type="button" className="btn btn-secondary" title="Keep the movie or the call in a floating window"
            onClick={() => { void popOut().then((ok) => { if (!ok) toast("This phone won't pop it out right now", 'warning') }) }}>
            <Icon name="expand" />Pop out
          </button>
        )}
      </div>
      {c.note && <p className="meta wp-call-note" role="status">{c.note}</p>}
      {!c.on && live && !canCall() && <p className="meta">This browser can't share a camera.</p>}
      <p className="meta">Camera, mic, reactions and <Icon name="settings" className="nav-icon wp-inline-icon" /> settings (camera position, name, rally) are in the player.</p>
    </section>
  )
}

// ── Companion mode: this phone is the camera, mic and remote of your TV ─────────
function CompanionOffer({ s }: { s: WatchState }) {
  const [busy, setBusy] = useState(false)
  return (
    <section className="glass wp-comp-offer" aria-label="Companion mode">
      <span className="wp-comp-icon" aria-hidden="true">{s.myTvIsTv ? '📺' : '🖥️'}</span>
      <span className="wp-comp-text">
        <span className="wp-comp-h">{s.myTvIsTv ? "You're watching on your TV" : "You're in the party on another device too"}</span>
        <span className="meta">{s.myTvIsTv
          ? "Use this phone as the TV's camera and mic, and its remote. The movie stays on the TV."
          : 'Use this phone as its camera and mic, and its remote. The movie stays on the other screen.'}</span>
      </span>
      <button type="button" className="btn btn-primary" disabled={busy || s.call.busy}
        onClick={() => { setBusy(true); void startCompanion().finally(() => setBusy(false)) }}>
        <Icon name="cam" />{busy ? 'Connecting…' : 'Use as companion'}
      </button>
    </section>
  )
}

function Companion({ s }: { s: WatchState }) {
  const [t, setT] = useState(roomTime())
  useEffect(() => { const iv = window.setInterval(() => setT(roomTime()), 500); return () => window.clearInterval(iv) }, [])
  const c = s.call
  const label = videoLabel()
  return (
    <div className="wp-main wp-comp">
      <section className="glass wp-comp-remote" aria-label="Your TV">
        <p className="disc-kicker">Companion mode · the movie plays on your {s.myTvIsTv ? 'TV' : 'other screen'}</p>
        <h2 className="section-h2 wp-comp-title">{label || (s.video ? 'Watch Party' : 'Nothing playing yet')}</h2>
        {s.video && <p className="meta num">{s.roomPlaying ? 'Playing' : 'Paused'} · {fmtTime(t)}</p>}
        <div className="wp-comp-pad" role="group" aria-label="Remote">
          <button type="button" className="wp-ctl wp-comp-btn" aria-label="Back 10 seconds" disabled={!s.video} onClick={() => companionSkip(-10)}><Icon name="back10" /></button>
          <button type="button" className="wp-ctl wp-comp-btn wp-comp-play" aria-label={s.roomPlaying ? 'Pause for everyone' : 'Play for everyone'} disabled={!s.video} onClick={companionPlay}>
            <Icon name={s.roomPlaying ? 'pause' : 'play'} />
          </button>
          <button type="button" className="wp-ctl wp-comp-btn" aria-label="Forward 10 seconds" disabled={!s.video} onClick={() => companionSkip(10)}><Icon name="fwd10" /></button>
        </div>
      </section>
      <section className="glass wp-comp-call" aria-label="Your camera and mic">
        <Orbs variant="strip" />
        <div className="wp-action-row">
          {!c.on ? (
            <button type="button" className="btn btn-primary" disabled={c.busy} onClick={() => void joinCall()}><Icon name="cam" />{c.busy ? 'Starting…' : 'Turn on camera'}</button>
          ) : (
            <>
              <button type="button" className={`btn ${c.muted ? 'btn-primary' : 'btn-secondary'}`} onClick={() => void toggleMute()}>
                <Icon name={c.muted ? 'mic' : 'micOff'} />{c.muted ? 'Talk' : 'Mute'}
              </button>
              {!c.micOnly && <button type="button" className="btn btn-secondary" onClick={toggleVideo}><Icon name={c.camOff ? 'cam' : 'camOff'} />{c.camOff ? 'Camera on' : 'Camera off'}</button>}
              {!c.micOnly && <button type="button" className="btn btn-secondary" onClick={() => void flipCam()}><Icon name="flip" />Flip</button>}
            </>
          )}
        </div>
        {c.note && <p className="meta" role="status">{c.note}</p>}
        <p className="meta">Your camera shows up as you, on the TV and for everyone. Stay muted unless you're talking: the TV's sound reaches your phone's mic.</p>
        <button type="button" className="btn btn-secondary" onClick={() => void watchHere()}><Icon name="watch" />Watch on this phone</button>
        <p className="meta">Leaving the TV? The movie and the call carry on here; your camera stays on.</p>
      </section>
    </div>
  )
}

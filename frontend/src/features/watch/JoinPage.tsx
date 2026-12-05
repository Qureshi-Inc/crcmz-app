// /watch/join?i=<invite>: where a private party's link lands, outside the app's shell and
// with no sign-in needed. Signed in: you join as yourself (straight into /watch/party).
// Not signed in: type the name everyone will see, and you're in as a guest. You watch,
// chat and join the call; the host picks what's on and controls playback.
import { useEffect, useState, type FormEvent, type ReactNode } from 'react'
import { useNavigate, useSearchParams } from 'react-router-dom'
import { useQuery } from '@tanstack/react-query'
import { useTitle } from '../../app/title'
import { Icon } from '../../components/Icon'
import { ApiError } from '../../lib/http'
import { readLocal, useDesktop, writeLocal } from '../../lib/media'
import { guestJoin, inviteInfo } from '../../lib/watch'
import { Orbs } from './Orbs'
import { Chat, PresencePill, ReactionsTray, Roster } from './Social'
import { Stage, usePlayerKeys } from './Stage'
import { endsIn } from './Private'
import { attachLayout, canCall, joinCall, leave, openParty, rejoin, startGuest, useWatch, type WatchState } from './session'

const NAME_KEY = 'watch.guestName'

export function JoinPage() {
  const [params] = useSearchParams()
  const invite = params.get('i') || ''
  const navigate = useNavigate()
  const info = useQuery({
    queryKey: ['watch', 'invite', invite], queryFn: ({ signal }) => inviteInfo(invite, signal),
    enabled: !!invite, retry: false, staleTime: Infinity, refetchOnWindowFocus: false,
  })
  const [joined, setJoined] = useState(false)
  useTitle(info.data?.hostName ? `${info.data.hostName}'s watch party` : 'Watch party')
  // Signed in: join as yourself, in the app.
  const room = info.data?.signedIn ? info.data.room : undefined
  useEffect(() => {
    if (!room) return
    openParty(room, invite)
    navigate('/watch/party', { replace: true })
  }, [room]) // eslint-disable-line react-hooks/exhaustive-deps

  let body
  if (!invite || info.isError) {
    body = (
      <Card title="This link doesn't work any more">
        <p>The party may have ended (the host ends it, or the link runs out after a day). Ask whoever sent it for a new one.</p>
      </Card>
    )
  } else if (info.isLoading || room) {
    body = <Card title="Opening the party…"><p className="dim">One moment.</p></Card>
  } else if (!joined) {
    body = <NameForm invite={invite} host={info.data!.hostName} expires={info.data!.expires} onJoined={() => setJoined(true)} />
  } else {
    body = <GuestParty />
  }
  return <main id="main" className="app-main wp-join-main" tabIndex={-1} style={{ outline: 'none' }}>{body}</main>
}

function Card({ title, children }: { title: string; children: ReactNode }) {
  return (
    <section className="glass wp-join" aria-labelledby="wp-join-h">
      <p className="disc-kicker">CRCMZ · Watch party</p>
      <h1 className="page-h1" id="wp-join-h">{title}</h1>
      {children}
    </section>
  )
}

function NameForm({ invite, host, expires, onJoined }: { invite: string; host: string; expires: number; onJoined: () => void }) {
  const [name, setName] = useState(() => readLocal<string>(NAME_KEY, ''))
  const [busy, setBusy] = useState(false)
  const [err, setErr] = useState('')
  async function submit(e: FormEvent) {
    e.preventDefault()
    if (busy || !name.trim()) return
    setBusy(true)
    setErr('')
    try {
      const j = await guestJoin(invite, name.trim())
      writeLocal(NAME_KEY, name.trim())
      startGuest(j)
      onJoined()
    } catch (e2) {
      setErr((e2 instanceof ApiError && e2.detail) || "Couldn't join the party. Try again.")
    } finally {
      setBusy(false)
    }
  }
  const here = `/app/watch/join?i=${encodeURIComponent(invite)}`
  return (
    <Card title={`${host} invited you to watch together`}>
      <p>Watch in sync, chat and talk on camera. No account needed. {host} picks what's on.</p>
      <form className="wp-join-form" onSubmit={submit}>
        <label className="field-label" htmlFor="wp-guest-name">Your name</label>
        <div className="wp-url-row">
          <input
            id="wp-guest-name" className="input" value={name} maxLength={32} autoComplete="nickname" autoFocus enterKeyHint="go"
            placeholder="What everyone will see" aria-invalid={!!err || undefined} aria-describedby={err ? 'wp-guest-err' : 'wp-guest-hint'}
            onChange={(e) => setName(e.target.value)}
          />
          <button type="submit" className="btn btn-primary" disabled={busy || !name.trim()}><Icon name="watch" />{busy ? 'Joining…' : 'Join'}</button>
        </div>
        {err
          ? <p className="field-err" id="wp-guest-err" role="alert">{err}</p>
          : <p className="field-hint" id="wp-guest-hint">You'll show as “{name.trim() || 'Your name'} (guest)”. The link works {endsIn(expires)}.</p>}
      </form>
      <p className="meta">In the clan? <a href={`/auth/login?next=${encodeURIComponent(here)}`}>Sign in</a> to join as yourself.</p>
    </Card>
  )
}

function GuestParty() {
  const s = useWatch()
  const desktop = useDesktop()
  const [rxOpen, setRxOpen] = useState(false)
  const [slot, setSlot] = useState<HTMLDivElement | null>(null)
  usePlayerKeys(true, setRxOpen)
  // The same camera placement as the party page (see WatchPage).
  const pos = s.fs && (s.orbPos === 'top' || s.orbPos === 'bottom') ? 'overBottom' : s.orbPos
  const onVideo = { over: 'side', overTop: 'top', overBottom: 'bottom' } as const
  const over = pos in onVideo ? <Orbs variant={onVideo[pos as keyof typeof onVideo]} /> : null
  const host = s.guest?.hostName || 'The host'
  return (
    <div className="page watch-page wp-guest">
      <div className="wp-head">
        <h1 className="page-h1" tabIndex={-1}>{host}'s watch party</h1>
        <PresencePill s={s} />
        <Roster s={s} max={desktop ? 8 : 4} />
        {s.active && s.status !== 'idle' && s.status !== 'ended' && (
          <button type="button" className="btn btn-secondary wp-leave" onClick={leave}><Icon name="signout" />Leave</button>
        )}
      </div>
      <GuestStatus s={s} />
      <div className="wp-layout">
        <div className="wp-main">
          <div className="wp-screen" ref={attachLayout} data-fs={s.fs} data-orbs={s.orbPos}>
            {pos === 'top' && <Orbs variant="strip" />}
            <Stage over={over} rxOpen={rxOpen} setRxOpen={setRxOpen} slot={desktop ? null : slot} />
            {pos === 'bottom' && <Orbs variant="strip" />}
          </div>
          {!desktop && <div ref={setSlot} className="wp-set-slot" />}
          {s.status === 'live' && (
            <section className="glass wp-actions" aria-label="Call">
              <div className="wp-action-row">
                {!s.call.on && (
                  <button type="button" className="btn btn-primary" disabled={s.call.busy || !canCall()} onClick={() => void joinCall()}>
                    <Icon name="cam" />{s.call.busy ? 'Starting…' : 'Join with camera'}
                  </button>
                )}
              </div>
              {s.call.note && <p className="meta wp-call-note" role="status">{s.call.note}</p>}
              {!s.call.on && !canCall() && <p className="meta">This browser can't share a camera.</p>}
              <p className="meta">You're a guest: you can watch, chat and talk. {host} picks what's on and controls playback.</p>
            </section>
          )}
        </div>
        <aside className="wp-side" aria-label="Reactions and chat">
          <ReactionsTray disabled={s.status !== 'live'} />
          <Chat />
        </aside>
      </div>
    </div>
  )
}

function GuestStatus({ s }: { s: WatchState }) {
  switch (s.status) {
    case 'ended':
      return (
        <div className="banner" role="alert">
          <span style={{ fontWeight: 700 }}>{s.error || 'This private party has ended.'} Thanks for watching!</span>
        </div>
      )
    case 'kicked':
      return <div className="banner" role="alert"><span style={{ fontWeight: 700 }}>The host removed you from the party.</span></div>
    case 'idle':
      return (
        <div className="banner" role="status">
          <span style={{ fontWeight: 700 }}>You left the watch party.</span>
          <button type="button" className="btn btn-secondary" onClick={rejoin}>Join again</button>
        </div>
      )
    case 'failed':
    case 'unavailable':
      return (
        <div className="banner" role="alert">
          <span style={{ fontWeight: 700 }}>{s.status === 'failed' && s.error ? s.error : "Can't reach the party right now."}</span>
          <button type="button" className="btn btn-secondary" onClick={rejoin}>Try again</button>
        </div>
      )
    default:
      return null
  }
}

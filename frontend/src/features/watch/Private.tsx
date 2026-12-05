// Private parties (watch_private.py): a member starts one, shares its link, and whoever
// has the link watches with them (squad members as themselves, anyone else as a guest
// on /watch/join). The clan's party is untouched.
import { useEffect, useState } from 'react'
import { useNavigate } from 'react-router-dom'
import { useQuery, useQueryClient } from '@tanstack/react-query'
import { Icon } from '../../components/Icon'
import { toast } from '../../components/toast'
import { ApiError } from '../../lib/http'
import { endPrivate, myPrivate, startPrivate, type PrivateParty } from '../../lib/watch'
import { ConfirmDialog } from '../clips/ClipSheet'
import { openParty, watchTogether, type WatchState } from './session'

/** "in 23 h", "in 40 min" */
export function endsIn(expires: number): string {
  const s = Math.max(0, expires - Date.now() / 1000)
  if (s >= 3600) return `in ${Math.round(s / 3600)} h`
  return `in ${Math.max(1, Math.round(s / 60))} min`
}

/** Share the link (the phone's share sheet), or copy it. */
export async function shareLink(p: PrivateParty) {
  const text = `Watch with me on CRCMZ: ${p.link}`
  try {
    if (navigator.share) { await navigator.share({ title: 'Watch party', text, url: p.link }); return }
  } catch (e) {
    if ((e as Error)?.name === 'AbortError') return
  }
  try {
    await navigator.clipboard.writeText(p.link)
    toast('Invite link copied')
  } catch {
    window.prompt('Copy the invite link', p.link)
  }
}

export const useMyPrivate = () =>
  useQuery({ queryKey: ['watch', 'private'], queryFn: ({ signal }) => myPrivate(signal), refetchInterval: 60_000, staleTime: 20_000 })

/** Start a private party (and play something in it, from a film's page), then go there. */
export function usePrivateStart() {
  const navigate = useNavigate()
  const qc = useQueryClient()
  const [busy, setBusy] = useState(false)
  async function go(play?: { url: string; title: string; at?: number }) {
    if (busy) return
    setBusy(true)
    try {
      const p = await startPrivate()
      openParty(p.room, '', p)
      if (play) watchTogether(play.url, play.title, play.at ?? 0)
      void qc.invalidateQueries({ queryKey: ['watch', 'private'] })
      // The share sheet needs a tap of its own (a phone refuses it after an await): the
      // party page puts "Invite link" first.
      navigate('/watch/party')
    } catch (e) {
      toast((e instanceof ApiError && e.detail) || "Couldn't start a private party", 'warning')
    } finally {
      setBusy(false)
    }
  }
  return { go, busy }
}

/** In the party: it's private, its link, and (for the host) End party. */
export function PrivateBar({ s }: { s: WatchState }) {
  const p = s.priv
  const navigate = useNavigate()
  const qc = useQueryClient()
  const [ask, setAsk] = useState(false)
  const [, tick] = useState(0)
  useEffect(() => { const t = window.setInterval(() => tick((n) => n + 1), 60_000); return () => window.clearInterval(t) }, [])
  if (!p || s.status === 'ended') return null
  async function end() {
    setAsk(false)
    try {
      await endPrivate(p!.room)
      void qc.invalidateQueries({ queryKey: ['watch', 'private'] })
      toast('Private party ended')
      openParty('')
      navigate('/watch')
    } catch (e) {
      toast((e instanceof ApiError && e.detail) || "Couldn't end the party", 'warning')
    }
  }
  return (
    <section className="glass wp-private" aria-label="Private party">
      <span className="wp-private-text">
        <span className="wp-private-h">{p.host ? 'Your private party' : `${p.hostName}'s private party`}</span>
        <span className="meta">Only people with the link can join, and the clan isn't told. The link stops working {endsIn(p.expires)}{p.host ? ', or when you end it' : ''}.</span>
      </span>
      <span className="wp-private-acts">
        <button type="button" className="btn btn-primary" onClick={() => void shareLink(p)}><Icon name="link" />Invite link</button>
        {p.host
          ? <button type="button" className="btn btn-secondary" onClick={() => setAsk(true)}><Icon name="leave" />End party</button>
          : <button type="button" className="btn btn-secondary" onClick={() => { openParty(''); navigate('/watch/party') }}><Icon name="squad" />Clan party</button>}
      </span>
      <ConfirmDialog
        open={ask} onOpenChange={setAsk} title="End the private party?" action="End party"
        body={<p>Everyone in it is dropped, guests too, and the link stops working.</p>}
        onConfirm={() => void end()}
      />
    </section>
  )
}

/** On the Movies home: the private parties you're in, to get back to. */
export function MyPrivateParties() {
  const q = useMyPrivate().data
  const navigate = useNavigate()
  if (!q?.parties.length) return null
  return (
    <ul className="wp-private-list" aria-label="Your private parties">
      {q.parties.map((p) => (
        <li key={p.room} className="glass mv-party wp-private-row">
          <span className="mv-party-text">
            <span className="mv-party-h">{p.host ? 'Your private party' : `${p.hostName}'s private party`}</span>
            <span className="meta">{p.guests ? `${p.guests} guest${p.guests === 1 ? '' : 's'} joined · ` : ''}the link works for another {endsIn(p.expires).replace('in ', '')}</span>
          </span>
          <span className="mv-party-acts">
            <button type="button" className="btn btn-primary" onClick={() => { openParty(p.room, '', p); navigate('/watch/party') }}><Icon name="watch" />Rejoin</button>
            <button type="button" className="btn btn-secondary" onClick={() => void shareLink(p)}><Icon name="link" />Link</button>
          </span>
        </li>
      ))}
    </ul>
  )
}

// Admin-only: is each on-prem store's nightly uploader working? A dot per store, then its run logs.
import { Link, useParams } from 'react-router-dom';
import { useState } from 'react';
import { useApi } from '../api';
import type { UploadState, UploadStatus, UploadsResponse } from '../types';

export const STATE_LABEL: Record<UploadState, string> = {
  ok: 'Working', failed: 'Last run failed', silent: 'Gone quiet', none: 'No uploader reporting yet', unknown: 'Unknown',
};

export function StateDot({ state }: { state: UploadState }) {
  return <span className={`dot upload-${state}`} title={STATE_LABEL[state]} />;
}

/** "Dec 27, 2:00 AM (5 h ago)" in the viewer's time zone. */
export function when(iso: string | null): string {
  if (!iso) return '—';
  const d = new Date(iso);
  const mins = Math.round((Date.now() - d.getTime()) / 60000);
  const ago = mins < 60 ? `${Math.max(mins, 0)} min ago` : mins < 48 * 60 ? `${Math.round(mins / 60)} h ago` : `${Math.round(mins / 1440)} days ago`;
  return `${d.toLocaleString(undefined, { month: 'short', day: 'numeric', hour: 'numeric', minute: '2-digit' })} (${ago})`;
}

/** Banners for stores whose uploads need attention: on the overview (every store) or one store's page. */
export function UploadBanners({ storeId }: { storeId?: string }) {
  const u = useApi<UploadsResponse>('/api/uploads');
  const bad = (u.data?.stores ?? []).filter((s) => (s.state === 'failed' || s.state === 'silent') && (!storeId || s.id === storeId));
  return (
    <>
      {bad.map((s) => (
        <div className="banner" key={s.id}>
          <b>{s.name}</b> uploads: {s.state === 'failed' ? 'the last nightly run failed' : 'gone quiet'}
          {s.message ? ` — ${s.message.replace(/\.$/, '')}` : ''}.{' '}
          {s.last_ok ?? s.last_upload ? `Last successful upload ${when(s.last_ok ?? s.last_upload)}.` : 'No successful upload yet.'} <Link to={`/uploads/${s.id}`}>See the logs</Link>
        </div>
      ))}
    </>
  );
}

function StoreLogs({ s }: { s: UploadStatus }) {
  const [pick, setPick] = useState<string | null>(s.runs[0]?.name ?? null);
  const log = useApi<{ name: string; text: string }>(pick ? `/api/uploads/${s.id}/logs/${pick}` : null);
  if (!s.runs.length) {
    return <div className="note">No run logs from {s.name} yet. They start arriving once the shop PC's uploader runs (nightly, and at startup).</div>;
  }
  return (
    <div className="upload-logs">
      <ul className="run-list">
        {s.runs.map((r) => (
          <li key={r.name}>
            <button type="button" className={r.name === pick ? 'active' : ''} onClick={() => setPick(r.name)}>
              <StateDot state={r.status === 'ok' ? 'ok' : 'failed'} /> {when(r.time)}
            </button>
          </li>
        ))}
      </ul>
      <div className="run-log">
        {log.error && <div className="error">{log.error}</div>}
        {log.loading && <div className="loading">Loading…</div>}
        {log.data && <pre>{log.data.text}</pre>}
      </div>
    </div>
  );
}

export default function Uploads() {
  const { storeId } = useParams();
  const u = useApi<UploadsResponse>('/api/uploads');
  const stores = u.data?.stores ?? [];
  const open = stores.find((s) => s.id === storeId);
  return (
    <div className="page">
      <div className="page-head">
        <div>
          <h1>Uploads</h1>
          <div className="sub">Each on-prem store's PC uploads its LifeSaver data every night and reports how the run went</div>
        </div>
      </div>
      {u.error && <div className="error">{u.error}</div>}
      {u.loading && !u.data && <div className="loading">Loading…</div>}
      {u.data && (
        <div className="card">
          <div className="tablewrap">
            <table className="data">
              <thead><tr><th>Store</th><th>Status</th><th>Last run</th><th>Last successful upload</th><th /></tr></thead>
              <tbody>
                {stores.map((s) => (
                  <tr key={s.id} className={s.id === storeId ? 'live' : ''}>
                    <td><Link to={`/uploads/${s.id}`}><StateDot state={s.state} /> {s.name}</Link></td>
                    <td className="text">{STATE_LABEL[s.state]}{s.message ? <span className="muted"> — {s.message}</span> : null}</td>
                    <td>{when(s.last_run)}</td>
                    <td>{when(s.last_ok ?? s.last_upload)}</td>
                    <td><Link to={`/uploads/${s.id}`}>Logs</Link></td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
          <p className="foot">Green: the last run worked. Red: it failed. Amber: nothing heard for over {u.data.silent_hours} hours (PC off or offline). Grey: no uploader has reported yet.</p>
        </div>
      )}
      {open && (
        <div className="card">
          <div className="card-head"><h2><StateDot state={open.state} /> {open.name}: run logs</h2></div>
          <StoreLogs key={open.id} s={open} />
        </div>
      )}
      {storeId && u.data && !open && <div className="error">No on-prem store “{storeId}”.</div>}
    </div>
  );
}

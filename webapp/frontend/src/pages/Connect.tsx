// Admin-only: how to plug the site's MCP server into Claude.
import { useState } from 'react';
import { useApi } from '../api';
import type { ConnectInfo } from '../types';

function Copy({ text, label }: { text: string; label: string }) {
  const [done, setDone] = useState(false);
  return (
    <button className="btn small" type="button" onClick={() => {
      navigator.clipboard.writeText(text).then(() => { setDone(true); setTimeout(() => setDone(false), 1500); }, () => {});
    }}>{done ? 'Copied' : label}</button>
  );
}

export default function Connect() {
  const c = useApi<ConnectInfo>('/api/connect');
  const url = c.data?.url ?? '';
  const cli = `claude mcp add --transport http frame-shop "${url}"`;
  return (
    <div className="page">
      <div className="page-head">
        <div>
          <h1>Connect to Claude</h1>
          <div className="sub">Ask Claude questions about every store's sales and customers, using the same data as this site</div>
        </div>
      </div>
      {c.error && <div className="error">{c.error}</div>}
      {c.loading && <div className="loading">Loading…</div>}
      {c.data && !c.data.enabled && (
        <div className="banner">The Claude connector isn't switched on for this site (no MCP token is set).</div>
      )}
      {c.data?.enabled && (
        <div className="connect">
          <div className="banner">This link is a password: anyone who has it can read every store's data. Share it only with the other admins, and ask for a new one if it leaks.</div>

          <div className="card">
            <div className="card-head"><h2>Your connector link</h2><div className="right"><Copy text={url} label="Copy link" /></div></div>
            <pre className="connect-url">{url}</pre>
          </div>

          <div className="card">
            <div className="card-head"><h2>In the Claude desktop app</h2></div>
            <p className="step-intro">You only do this once. It takes about two minutes.</p>
            <ol className="steps big">
              <li>
                On this page, click <b>Copy link</b> (top right of the box above).
                <div className="step-note">Nothing visible happens. The link is now saved, ready to paste in step 6.</div>
              </li>
              <li>Open the <b>Claude</b> app on your computer.</li>
              <li>
                In the column on the left, near the bottom, click <b>Explore</b>.
                <div className="step-note">It's just above <b>Search</b> and your name.</div>
              </li>
              <li>
                At the top of the page, next to the big word <b>Explore</b>, click <b>Plugins</b>.
                <div className="step-note">Not <b>Artifacts</b>. <b>Plugins</b> is the one to its right.</div>
              </li>
              <li>
                Find the black <b>Add</b> button. It's on the right, at the end of the long <b>Search</b> box. Click it, and in the list that opens, click <b>Add custom connector</b>.
                <div className="step-note">It's the second item, with a chain-link icon.</div>
              </li>
              <li>
                A box opens. Click in the <b>Server URL</b> field and paste the link: press <b>⌘ Command</b> and <b>V</b> together. Then click the black button in the bottom-right corner of the box.
              </li>
              <li>
                The box now shows the link and two settings. Check them:
                <ul>
                  <li><b>Name</b> should say <b>Frame Shop</b>. If it doesn't, type <b>Frame Shop</b>.</li>
                  <li><b>Sign-in method</b> should say <b>No sign-in</b>. Leave it as it is.</li>
                  <li>Don't click <b>Add extra header</b>.</li>
                </ul>
              </li>
              <li>Click the black <b>Add</b> button in the bottom-right corner.</li>
              <li>
                Check that it worked: <b>Frame Shop</b> now appears in the list under <b>Your plugins</b>.
              </li>
              <li>
                To use it, click <b>New chat</b> (top of the left column) and ask something like <i>"How did each store do last month?"</i>
                <div className="step-note">If Claude asks for permission to use Frame Shop, click <b>Allow</b>. If it says it can't see the shop's data, click the <b>+</b> next to the message box and make sure <b>Frame Shop</b> is switched on.</div>
              </li>
            </ol>
          </div>

          <div className="card">
            <div className="card-head"><h2>In Claude Code</h2><div className="right"><Copy text={cli} label="Copy command" /></div></div>
            <pre className="connect-url">{cli}</pre>
          </div>

          <div className="card">
            <div className="card-head"><h2>What Claude can do with it</h2></div>
            <ul className="steps">
              <li>List the stores and how current each one's data is.</li>
              <li>Pull the five retention KPIs, run any report the Reports tab can, or answer with read-only SQL.</li>
              <li>Cover every store at once (pooled) or a single store. On-prem stores have the full detail; cloud stores have work orders, customers, dates, status and discounts.</li>
              <li>It only reads; it never changes anything.</li>
            </ul>
          </div>
        </div>
      )}
    </div>
  );
}

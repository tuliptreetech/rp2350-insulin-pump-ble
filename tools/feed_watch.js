/* The banner every live view shows when its data stops arriving. Served at /feed_watch.js by
 * battery_view.py, pump_view.py and the bridge's ble_view.py (see feed_watch.py).
 *
 *   const feed = FeedWatch({ viewer: "pump_view.py", restart: "emerson run -p 8079 tools/pump_view.py" });
 *   const d = await feed.get(`/data?since=${since}`);   // throws when the server doesn't answer
 *   if (feed.restarted) { ...start over: a new server... }
 *
 * Two ways the data stops:
 *   - the server doesn't answer (killed, or it exited because its session went away): the request
 *     fails or takes over 4 s;
 *   - the server answers, but its own reads of the emulator have stopped: d.feed.age, the seconds
 *     since its last good read, passes STALE_S.
 * Either one shows a red banner, dims the page and puts a warning sign in the tab title. A neutral
 * d.feed.notice (a paused session, no phone attached) shows as a grey banner. */
(function () {
  const STALE_S = 3, TIMEOUT_MS = 4000;

  const css = document.createElement("style");
  css.textContent = `
:root { --fw-err: #b42323; --fw-err-bg: #fdecec; --fw-err-line: #f1b5b5;
        --fw-info: #4a525d; --fw-info-bg: #eef1f4; --fw-info-line: #d5dae0; }
@media (prefers-color-scheme: dark) {
  :root { --fw-err: #ff8a8a; --fw-err-bg: #3a1c1f; --fw-err-line: #6b2c31;
          --fw-info: #b3bcc7; --fw-info-bg: #20252c; --fw-info-line: #2f363f; }
}
.feedbar { position: sticky; top: 0; z-index: 20; display: none; gap: 12px; align-items: flex-start;
  padding: 10px 16px; border-bottom: 1px solid; font: 14px/1.4 -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif; }
.feedbar.on { display: flex; }
.feedbar.err { background: var(--fw-err-bg); color: var(--fw-err); border-color: var(--fw-err-line); }
.feedbar.info { background: var(--fw-info-bg); color: var(--fw-info); border-color: var(--fw-info-line); }
.feedbar .fw-icon { font-size: 20px; line-height: 1.2; }
.feedbar .fw-what { font-weight: 600; }
.feedbar .fw-why { font-size: 13px; opacity: .9; overflow-wrap: anywhere; }
.feedbar code { font: 12px ui-monospace, SFMono-Regular, Menlo, monospace; padding: 1px 5px; border-radius: 4px;
  background: rgba(127,127,127,.15); white-space: normal; word-break: break-all; }
body.feed-stale main { opacity: .45; filter: grayscale(.7); transition: opacity .3s, filter .3s; }
`;
  document.head.appendChild(css);

  const esc = s => String(s).replace(/[&<>"]/g, c => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" }[c]));
  const dur = s => s < 90 ? `${Math.round(s)} s` : s < 5400 ? `${Math.round(s / 60)} min` : `${(s / 3600).toFixed(1)} h`;
  const clock = ms => new Date(ms).toLocaleTimeString();

  window.FeedWatch = function ({ viewer, restart }) {
    const bar = document.createElement("div");
    bar.className = "feedbar"; bar.setAttribute("role", "status"); bar.setAttribute("aria-live", "polite");
    document.body.prepend(bar);
    const title = document.title;
    let lastOk = null;      // when the server last answered (page clock)
    let failing = null;     // { since, why }: the server isn't answering
    let feed = null;        // the server's last report
    let server = null;

    function show(level, icon, what, why) {
      bar.className = `feedbar on ${level}`;
      bar.innerHTML = `<div class="fw-icon">${icon}</div><div><div class="fw-what">${what}</div><div class="fw-why">${why}</div></div>`;
      const stale = level === "err";
      document.body.classList.toggle("feed-stale", stale);
      document.title = stale ? `⚠ ${title}` : title;
    }
    function hide() {
      bar.className = "feedbar";
      document.body.classList.remove("feed-stale");
      document.title = title;
    }

    function render() {
      const now = Date.now();
      const asOf = lastOk ? ` What's below is as of ${clock(lastOk - (feed ? feed.age * 1000 : 0))}.` : "";
      if (failing) {
        const gone = (now - failing.since) / 1000;
        show("err", "⛔", `No data for ${dur(gone)}: ${esc(viewer)} isn't answering`,
          `${location.host} gave ${esc(failing.why)}. The viewer exits when its emulator session stops, or it was ` +
          `stopped. Start the session again, then the viewer: <code>${esc(restart)}</code> (or re-run the scenario ` +
          `that started it). This page picks it up by itself.${asOf}`);
      } else if (feed && feed.age + (now - lastOk) / 1000 > STALE_S) {
        const age = feed.age + (now - lastOk) / 1000;
        show("err", "⚠", `No data from ${esc(feed.source)} for ${dur(age)}`,
          `${esc(viewer)} is up, but its reads of the emulator have stopped` +
          (feed.error ? `: ${esc(feed.error)}` : ".") + asOf);
      } else if (feed && feed.notice) {
        show("info", "ℹ", esc(feed.notice.what), esc(feed.notice.why || ""));
      } else {
        hide();
      }
    }
    setInterval(render, 1000);

    const api = {
      restarted: false,
      async get(url) {
        const ac = new AbortController(), timer = setTimeout(() => ac.abort(), TIMEOUT_MS);
        try {
          const r = await fetch(url, { signal: ac.signal, cache: "no-store" });
          if (!r.ok) throw new Error(`HTTP ${r.status}`);
          const d = await r.json();
          lastOk = Date.now(); failing = null; feed = d.feed || null;
          api.restarted = !!(feed && server !== null && feed.server !== server);
          if (feed) server = feed.server;
          render();
          return d;
        } catch (e) {
          if (!failing) failing = {
            // from the last good read, not the last answer: a viewer losing its session answers
            // with old data for a few seconds before it exits
            since: lastOk ? lastOk - (feed ? feed.age * 1000 : 0) : Date.now(),
            why: e.name === "AbortError" ? `no answer in ${TIMEOUT_MS / 1000} s` : `“${e.message || e}”`,
          };
          render();
          throw e;
        } finally { clearTimeout(timer); }
      },
    };
    return api;
  };
})();

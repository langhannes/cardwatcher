/* Cloudflare block alert, loaded on every app page.
 *
 * When the scraper hits a Cloudflare check it pauses the whole download queue
 * (status "blocked") and waits for a human. This polls the download status and,
 * while blocked, shows a banner with the actions, fires a desktop notification
 * once per block, and flashes the tab title so it's noticed from another tab.
 *
 * The check has to be passed in the scraping Chrome itself (Cloudflare's
 * clearance is bound to that browser), so "Solve here" shows a live screenshot
 * of it, taken by Chrome, and relays your tap into it. That works from a phone
 * with the laptop shut and locked.
 */
(function () {
	const POLL_MS = 5000;
	let notifiedFor = null;   // blocked_since of the block we already notified
	let titleTimer = null;
	const baseTitle = document.title;

	function post(url) {
		return fetch(url, { method: 'POST' }).then(r => r.json()).catch(() => ({}));
	}

	function el(tag, attrs, text) {
		const e = document.createElement(tag);
		Object.assign(e, attrs || {});
		if (text) e.textContent = text;
		return e;
	}

	function buildBanner() {
		const bar = el('div', { id: 'cfAlert' });
		bar.style.cssText = [
			'position:fixed', 'top:0', 'left:0', 'right:0', 'z-index:100000',
			'background:#b45309', 'color:#fff', 'padding:10px 16px',
			'font:14px/1.4 system-ui,sans-serif', 'display:none',
			'box-shadow:0 2px 8px rgba(0,0,0,.35)', 'flex-wrap:wrap',
			'gap:8px 12px', 'align-items:center'
		].join(';');
		const msg = el('span', { id: 'cfAlertMsg' });
		msg.style.cssText = 'flex:1 1 320px';
		bar.appendChild(msg);

		const btnCss = 'background:#fff;color:#7c2d12;border:0;border-radius:4px;' +
			'padding:4px 10px;font-weight:600;cursor:pointer';
		const solve = el('button', { id: 'cfSolveBtn' }, 'Solve here');
		const show = el('button', { id: 'cfShowBtn' }, 'Show browser window');
		const resume = el('button', { id: 'cfResumeBtn' }, "I've solved it");
		const stop = el('button', { id: 'cfStopBtn' }, 'Stop scraping');
		const notif = el('button', { id: 'cfNotifBtn' }, 'Enable desktop alerts');
		[solve, show, resume, stop, notif].forEach(b => { b.style.cssText = btnCss; bar.appendChild(b); });
		stop.style.background = 'transparent';
		stop.style.color = '#fff';
		stop.style.border = '1px solid #fff';

		solve.onclick = openSolver;
		show.onclick = () => post('/api/download/show_browser');
		resume.onclick = () => post('/api/download/resume').then(poll);
		stop.onclick = () => post('/api/download/stop').then(poll);
		notif.onclick = () => {
			if (window.Notification) Notification.requestPermission().then(poll);
		};
		document.body.appendChild(bar);
		return bar;
	}

	function fmtAgo(since) {
		const s = Math.max(0, Math.floor(Date.now() / 1000 - since));
		return s < 60 ? s + 's' : Math.floor(s / 60) + 'm ' + (s % 60) + 's';
	}

	function flashTitle(on) {
		if (on && !titleTimer) {
			let flip = false;
			titleTimer = setInterval(() => {
				flip = !flip;
				document.title = flip ? '⚠ Cloudflare check' : baseTitle;
			}, 1200);
		} else if (!on && titleTimer) {
			clearInterval(titleTimer);
			titleTimer = null;
			document.title = baseTitle;
		}
	}

	function notify(data) {
		if (notifiedFor === data.blocked_since) return;
		notifiedFor = data.blocked_since;
		if (!window.Notification || Notification.permission !== 'granted') return;
		const denied = data.block_kind === 'denied' || data.block_kind === 'login';
		const n = new Notification('CardWatcher: scraping paused', {
			body: data.block_kind === 'login'
				? "CardMarket answered 'please login and retry'. Wait a while, then Retry."
				: denied
				? 'CardMarket/Cloudflare is refusing access. Wait a while, then Resume.'
				: 'Cloudflare wants a human check. Tick the box in the Chrome window.',
			tag: 'cardwatcher-cloudflare',
			requireInteraction: true,
		});
		n.onclick = () => { window.focus(); post('/api/download/show_browser'); n.close(); };
	}

	// ---- remote solver ---------------------------------------------------
	let solver = null, solverTimer = null;

	function openSolver() {
		if (!solver) {
			solver = el('div', { id: 'cfSolver' });
			solver.style.cssText = 'position:fixed;inset:0;z-index:100001;background:rgba(0,0,0,.92);' +
				'display:flex;flex-direction:column;align-items:center;padding:12px;overflow:auto;' +
				'font:14px/1.4 system-ui,sans-serif;color:#fff';
			const head = el('div');
			head.style.cssText = 'display:flex;gap:12px;align-items:center;width:100%;max-width:1280px;margin-bottom:8px';
			const txt = el('span', { id: 'cfSolverMsg' },
				'Tap the checkbox in the picture. It updates every second.');
			txt.style.flex = '1';
			const close = el('button', {}, 'Close');
			close.style.cssText = 'background:#fff;color:#000;border:0;border-radius:4px;padding:4px 12px;font-weight:600';
			close.onclick = closeSolver;
			head.append(txt, close);
			const wrap = el('div');
			wrap.style.cssText = 'position:relative;width:100%;max-width:1280px';
			const img = el('img', { id: 'cfSolverImg', alt: 'Blocked page' });
			img.style.cssText = 'width:100%;display:block;cursor:crosshair;background:#222;min-height:200px;touch-action:manipulation';
			const dot = el('div', { id: 'cfSolverDot' });
			dot.style.cssText = 'position:absolute;width:24px;height:24px;margin:-12px 0 0 -12px;border:3px solid #f59e0b;' +
				'border-radius:50%;pointer-events:none;display:none';
			const marks = el('div', { id: 'cfSolverMarks' });
			marks.style.cssText = 'position:absolute;inset:0;pointer-events:none';
			wrap.append(img, marks, dot);
			const hist = el('div', { id: 'cfSolverHistory' });
			hist.style.cssText = 'width:100%;max-width:1280px;margin-top:12px';
			solver.append(head, wrap, hist);
			document.body.appendChild(solver);

			img.addEventListener('click', ev => {
				const r = img.getBoundingClientRect();
				const fx = (ev.clientX - r.left) / r.width, fy = (ev.clientY - r.top) / r.height;
				dot.style.left = (fx * 100) + '%';
				dot.style.top = (fy * 100) + '%';
				dot.style.display = 'block';
				fetch('/api/download/challenge/click', {
					method: 'POST', headers: { 'Content-Type': 'application/json' },
					body: JSON.stringify({ fx, fy })
				}).then(r => r.json()).then(res => {
					document.getElementById('cfSolverMsg').textContent = res.success
						? 'Tap sent. Wait for the picture to update…'
						: 'Tap failed: ' + (res.message || 'unknown error');
					setTimeout(() => { dot.style.display = 'none'; }, 1500);
				}).catch(() => {});
			});
		}
		solver.style.display = 'flex';
		refreshShot();
		loadHistory();
		if (!solverTimer) solverTimer = setInterval(refreshShot, 1000);
	}

	// ---- previous solves (from the tap log) -------------------------------
	// Green rings on the live picture mark where earlier challenges were
	// solved (the last tap before each cleared). Positions are fractions of
	// the screenshot, so a ring is only exact when the window had the same
	// size then: the list says when it didn't.
	function shotUrl(path) {
		return path ? '/api/download/challenge/shot/' + encodeURIComponent(path.split('/').pop()) : null;
	}

	function loadHistory() {
		fetch('/api/download/challenge/history?limit=20')
			.then(r => r.json())
			.then(renderHistory)
			.catch(() => {});
	}

	function renderHistory(episodes) {
		const marks = document.getElementById('cfSolverMarks');
		const hist = document.getElementById('cfSolverHistory');
		marks.textContent = '';
		hist.textContent = '';
		const past = (episodes || []).filter(e => e.outcome); // skip the open one
		const solved = past.filter(e => e.solution);

		solved.forEach((e, i) => {
			const s = e.solution;
			const m = el('div', { title: (e.ts || '').replace('T', ' ').slice(0, 16) });
			m.style.cssText = 'position:absolute;width:16px;height:16px;margin:-8px 0 0 -8px;' +
				'border:2px solid #22c55e;border-radius:50%;opacity:' + (i === 0 ? '1' : '0.55') +
				';left:' + (s.fx * 100) + '%;top:' + (s.fy * 100) + '%';
			marks.appendChild(m);
		});

		const title = el('div', {}, past.length
			? 'Previous challenges (' + solved.length + ' of ' + past.length + ' solved by a tap here; green rings = winning taps, brightest = latest)'
			: 'No previous challenges logged yet.');
		title.style.cssText = 'font-weight:600;margin-bottom:6px';
		hist.appendChild(title);

		past.forEach(e => {
			const row = el('div');
			row.style.cssText = 'display:flex;gap:10px;align-items:center;padding:6px 0;border-top:1px solid #444';
			const s = e.solution;
			const url = s && shotUrl(s.screenshot);
			if (url) {
				const a = el('a', { href: url, target: '_blank' });
				const t = el('img', { src: url, alt: 'Page at the winning tap', loading: 'lazy' });
				t.style.cssText = 'width:120px;display:block;border:1px solid #555';
				a.appendChild(t);
				row.appendChild(a);
			}
			const when = (e.ts || '').replace('T', ' ').slice(0, 16);
			const bits = [when, e.page || '?', e.outcome,
				e.taps.length + (e.taps.length === 1 ? ' tap' : ' taps'),
				e.secs != null ? Math.round(e.secs) + 's' : null];
			if (s) bits.push('at ' + Math.round(s.fx * 100) + '% / ' + Math.round(s.fy * 100) + '%' +
				(s.vw && s.vh ? ' of ' + s.vw + '×' + s.vh : ''));
			const txt = el('span', {}, bits.filter(Boolean).join(' · '));
			row.appendChild(txt);
			hist.appendChild(row);
		});
	}

	function refreshShot() {
		const img = document.getElementById('cfSolverImg');
		const next = new Image();
		next.onload = () => { img.src = next.src; };
		next.src = '/api/download/challenge/screenshot?t=' + Date.now();
	}

	function closeSolver() {
		if (solver) solver.style.display = 'none';
		if (solverTimer) { clearInterval(solverTimer); solverTimer = null; }
	}

	let bar = null;
	function apply(data) {
		const blocked = data && data.status === 'blocked' && data.block_kind;
		if (!bar) {
			if (!blocked) return;
			bar = buildBanner();
		}
		if (!blocked) {
			closeSolver();
			bar.style.display = 'none';
			flashTitle(false);
			return;
		}
		const denied = data.block_kind === 'denied' || data.block_kind === 'login';
		const page = data.current_page ? ' (at ' + data.current_page + ')' : '';
		document.getElementById('cfAlertMsg').textContent = data.block_kind === 'login'
			? "⛔ CardMarket answered 'please login and retry'" + page +
			  '. All scraping is paused for ' + fmtAgo(data.blocked_since) +
			  '. Give it time (an hour or more), then press Retry.'
			: denied
			? '⛔ Cloudflare is denying access / rate limiting' + page +
			  '. All scraping is paused for ' + fmtAgo(data.blocked_since) +
			  '. Give it time (an hour or more), then press Retry.'
			: '⚠ Cloudflare check' + page + ' — all scraping is paused (' +
			  fmtAgo(data.blocked_since) + '). Press "Solve here" (or tick the box in the Chrome window); ' +
			  'it continues by itself once solved.';
		document.getElementById('cfResumeBtn').textContent = denied ? 'Retry once' : "I've solved it";
		document.getElementById('cfShowBtn').style.display = denied ? 'none' : '';
		document.getElementById('cfSolveBtn').style.display = denied ? 'none' : '';
		if (denied) closeSolver();
		document.getElementById('cfNotifBtn').style.display =
			(window.Notification && Notification.permission === 'default') ? '' : 'none';
		bar.style.display = 'flex';
		flashTitle(true);
		notify(data);
	}

	function poll() {
		return fetch('/api/download/status')
			.then(r => r.json())
			.then(apply)
			.catch(() => {});
	}

	function start() {
		poll();
		setInterval(poll, POLL_MS);
	}
	if (document.readyState === 'loading') {
		document.addEventListener('DOMContentLoaded', start);
	} else {
		start();
	}
})();

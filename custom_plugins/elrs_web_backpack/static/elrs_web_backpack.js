/* ELRS Web Backpack — browser side of the link.
 *
 * The RotorHazard server builds the MSP packets and pushes them here over
 * socket.io; this file writes them to the ExpressLRS backpack plugged into
 * THIS computer's USB port using the Web Serial API, and forwards whatever
 * the backpack answers back to the server. The transmitting radio therefore
 * sits next to the race director rather than next to the timing gate.
 *
 * Settings page: a full transmitter panel (connect, status, firmware, byte
 * counters, bind / wifi / OSD test buttons).
 * Run / Marshal / Format pages: a compact status card in the shared
 * #rh-plugin-dock, and — more importantly — the script itself, so that
 * navigating between RotorHazard pages silently re-opens the port instead
 * of dropping the link.
 *
 * Web Serial needs a secure context. Over plain http://<timer-ip>:5000 the
 * API is missing; the panel then explains the two ways out (allow the origin
 * in chrome://flags, or reach the server through an ssh tunnel on
 * http://localhost). */
(function () {
	'use strict';

	if (window.__rhElrsWebBackpack) { return; }
	window.__rhElrsWebBackpack = true;
	if (typeof io === 'undefined') { return; }

	var EV_TX = 'ewb_tx', EV_RX = 'ewb_rx', EV_HELLO = 'ewb_hello',
		EV_BYE = 'ewb_bye', EV_PING = 'ewb_ping', EV_STATE = 'ewb_state',
		EV_GET_STATE = 'ewb_get_state', EV_ACTION = 'ewb_action';

	var BAUD_RATE = 460800;
	var PING_MS = 2000;
	var RX_FLUSH_MS = 20;

	var LS_ID = 'ewb_client_id';
	var LS_NAME = 'ewb_client_name';
	var LS_DEVICE = 'ewb_device';

	var socket = io.connect(location.protocol + '//' + document.domain + ':' + location.port);

	var port = null;              // the open SerialPort, if any
	var writer = null;            // its writable stream writer
	var reader = null;            // its readable stream reader
	var writeChain = Promise.resolve();
	var closing = false;
	var pingTimer = null;
	var rxBuffer = [];            // bytes read but not yet forwarded
	var rxTimer = null;
	var counters = { tx: 0, rx: 0 };
	var probeWaiters = [];        // resolvers waiting for any backpack answer
	var status = { state: 'idle', detail: '', deviceLabel: '', version: null };
	var serverState = null;

	//
	// -------------------------------------------------------------- helpers
	//

	function ls(key, value) {
		try {
			if (value === undefined) { return localStorage.getItem(key); }
			localStorage.setItem(key, value);
		} catch (e) {}
		return value;
	}

	function clientId() {
		var id = ls(LS_ID);
		if (!id) {
			id = 'pc-' + Math.random().toString(36).slice(2, 10);
			ls(LS_ID, id);
		}
		return id;
	}

	function clientName() { return ls(LS_NAME) || 'operator PC'; }

	function label() {
		return clientName() + (status.deviceLabel ? ' (' + status.deviceLabel + ')' : '');
	}

	function supported() {
		return !!(navigator.serial && window.isSecureContext);
	}

	function toBase64(bytes) {
		var out = '', chunk = 0x8000;
		for (var i = 0; i < bytes.length; i += chunk) {
			out += String.fromCharCode.apply(
				null, bytes.subarray ? bytes.subarray(i, i + chunk)
					: bytes.slice(i, i + chunk));
		}
		return btoa(out);
	}

	function fromBase64(str) {
		var raw = atob(str), out = new Uint8Array(raw.length);
		for (var i = 0; i < raw.length; i++) { out[i] = raw.charCodeAt(i); }
		return out;
	}

	function hex4(n) {
		return ('000' + (n || 0).toString(16)).slice(-4);
	}

	function describePort(p) {
		var info = (p && p.getInfo) ? p.getInfo() : {};
		if (info.usbVendorId == null) { return 'serial port'; }
		return hex4(info.usbVendorId) + ':' + hex4(info.usbProductId);
	}

	function sleep(ms) {
		return new Promise(function (done) { setTimeout(done, ms); });
	}

	function fmtBytes(n) {
		n = n || 0;
		if (n < 1024) { return n + ' B'; }
		if (n < 1024 * 1024) { return (n / 1024).toFixed(1) + ' kB'; }
		return (n / 1024 / 1024).toFixed(1) + ' MB';
	}

	function setStatus(state, detail) {
		status.state = state;
		if (detail !== undefined) { status.detail = detail; }
		render();
	}

	//
	// ------------------------------------------------------------- MSP probe
	//
	// Only one frame is ever built here: the version request used to prove
	// that the device on this port really is a backpack. Everything else is
	// framed on the server.

	function crc8(byteArray) {
		var crc = 0;
		for (var i = 0; i < byteArray.length; i++) {
			crc ^= byteArray[i];
			for (var b = 0; b < 8; b++) {
				crc = (crc & 0x80) ? ((crc << 1) ^ 0xD5) & 0xFF : (crc << 1) & 0xFF;
			}
		}
		return crc;
	}

	function versionRequestFrame() {
		var body = [0x00, 0x10, 0x00, 0x00, 0x00];   // flags, function 0x0010, length 0
		var frame = [0x24, 0x58, 0x3C];              // '$', 'X', '<'
		frame = frame.concat(body);
		frame.push(crc8(body));
		return new Uint8Array(frame);
	}

	function awaitAnswer(ms) {
		return new Promise(function (resolve) {
			var done = false;
			function finish(ok) {
				if (done) { return; }
				done = true;
				var idx = probeWaiters.indexOf(finish);
				if (idx >= 0) { probeWaiters.splice(idx, 1); }
				resolve(ok);
			}
			probeWaiters.push(finish);
			setTimeout(function () { finish(false); }, ms);
		});
	}

	function noteAnswer() {
		while (probeWaiters.length) { probeWaiters.pop()(true); }
	}

	//
	// -------------------------------------------------------------- the port
	//

	function rememberDevice(p) {
		var info = (p && p.getInfo) ? p.getInfo() : {};
		if (info.usbVendorId != null) {
			ls(LS_DEVICE, info.usbVendorId + ':' + info.usbProductId);
		}
	}

	function matchesRemembered(p) {
		var want = ls(LS_DEVICE);
		if (!want) { return false; }
		var info = (p && p.getInfo) ? p.getInfo() : {};
		return want === (info.usbVendorId + ':' + info.usbProductId);
	}

	/* Opens the port, quietens the reset lines, starts the read loop and
	   proves the device answers MSP. */
	function open(p) {
		if (port) { return Promise.resolve(); }

		setStatus('opening', 'opening ' + describePort(p));

		return p.open({
			baudRate: BAUD_RATE,
			dataBits: 8,
			stopBits: 1,
			parity: 'none',
			flowControl: 'none',
			bufferSize: 4096
		}).then(function () {
			port = p;
			status.deviceLabel = describePort(p);
			// DTR/RTS drive the auto-reset circuit on most ESP boards; keep
			// both deasserted so opening the port does not reboot the ESP
			return quiet();
		}).then(function () {
			writer = port.writable.getWriter();
			readLoop();
			return probe();
		}).then(function (answered) {
			status.version = null;
			rememberDevice(p);
			setStatus('open', answered ? '' : 'no MSP answer — check the firmware');
			socket.emit(EV_HELLO, { id: clientId(), label: label(), answered: answered });
			startPing();
		}).catch(function (err) {
			var message = (err && err.message) ? err.message : String(err);
			return close(true).then(function () {
				if (/failed to open/i.test(message)) {
					// the OS refused the port: something else is holding it
					var srv = serverState && serverState.server;
					if (srv && srv.connected) {
						// not a fault at all — the server transmits through
						// this very backpack, the browser simply cannot have
						// it at the same time
						setStatus('idle',
							'the port is held by the RotorHazard server ('
							+ srv.port + ') — no browser connection needed');
					} else {
						setStatus('error', 'could not open the port — it is '
							+ 'in use by another program (serial monitor, '
							+ 'configurator, flasher...)');
					}
				} else {
					setStatus('error', message);
				}
			});
		});
	}

	function quiet() {
		if (!port.setSignals) { return Promise.resolve(); }
		return port.setSignals({ dataTerminalReady: false, requestToSend: false })
			.catch(function () {});
	}

	/* Reboots the ESP without entering the bootloader: EN low via RTS while
	   DTR (GPIO0) stays high. */
	function resetPulse() {
		if (!port.setSignals) { return sleep(0); }
		return port.setSignals({ dataTerminalReady: false, requestToSend: true })
			.then(function () { return sleep(120); })
			.then(function () {
				return port.setSignals({ dataTerminalReady: false, requestToSend: false });
			})
			.then(function () { return sleep(1200); })
			.catch(function () {});
	}

	/* The chip usually reboots the moment the port opens (the browser wiggles
	   DTR/RTS before we can quieten them), and while it boots our bytes fall
	   on deaf ears. So the version request is repeated for several seconds,
	   with one reset pulse mid-way — the first answer wins. */
	function probe() {
		setStatus('opening', 'looking for a backpack');
		var attempt = 0;
		function tryOnce() {
			attempt++;
			if (attempt > 8) { return Promise.resolve(false); }
			if (attempt === 5) {
				setStatus('opening', 'no answer yet — restarting the device');
				return resetPulse().then(tryOnce);
			}
			return ask(900).then(function (ok) {
				return ok ? true : tryOnce();
			});
		}
		return sleep(600).then(tryOnce);
	}

	function ask(ms) {
		return write(versionRequestFrame()).then(function () {
			return awaitAnswer(ms);
		});
	}

	function write(bytes) {
		if (!writer) { return Promise.resolve(); }
		writeChain = writeChain.then(function () {
			if (!writer) { return; }
			counters.tx += bytes.length;
			return writer.write(bytes);
		}).catch(function (err) {
			logLine('write failed: ' + ((err && err.message) || err));
			return close(true);
		});
		return writeChain;
	}

	function readLoop() {
		if (!port || !port.readable) { return; }

		reader = port.readable.getReader();
		(function pump() {
			reader.read().then(function (result) {
				if (result.value && result.value.length) {
					counters.rx += result.value.length;
					queueRx(result.value);
				}
				if (result.done) {
					releaseReader();
					return;
				}
				pump();
			}).catch(function () {
				releaseReader();
				if (!closing) {
					setStatus('error', 'the device went away');
					close(true);
				}
			});
		})();
	}

	function releaseReader() {
		if (!reader) { return; }
		try { reader.releaseLock(); } catch (e) {}
		reader = null;
	}

	/* Bytes are forwarded in small batches: a burst of goggle answers should
	   not turn into a burst of socket messages. */
	function queueRx(bytes) {
		for (var i = 0; i < bytes.length; i++) { rxBuffer.push(bytes[i]); }
		if (containsResponse(bytes)) { noteAnswer(); }
		if (rxTimer) { return; }
		rxTimer = setTimeout(flushRx, RX_FLUSH_MS);
	}

	function containsResponse(bytes) {
		for (var i = 0; i + 2 < bytes.length; i++) {
			if (bytes[i] === 0x24 && bytes[i + 1] === 0x58) { return true; }
		}
		return false;
	}

	function flushRx() {
		rxTimer = null;
		if (!rxBuffer.length) { return; }
		var payload = new Uint8Array(rxBuffer);
		rxBuffer = [];
		socket.emit(EV_RX, { id: clientId(), d: toBase64(payload) });
	}

	function startPing() {
		stopPing();
		pingTimer = setInterval(function () {
			if (!port) { return; }
			socket.emit(EV_PING, {
				id: clientId(), label: label(),
				tx_bytes: counters.tx, rx_bytes: counters.rx
			});
		}, PING_MS);
	}

	function stopPing() {
		if (pingTimer) { clearInterval(pingTimer); pingTimer = null; }
	}

	function close(silent) {
		if (!port) {
			if (!silent) { socket.emit(EV_BYE, { id: clientId() }); }
			return Promise.resolve();
		}

		closing = true;
		stopPing();
		var p = port;
		port = null;

		var chain = writeChain.catch(function () {});
		if (writer) {
			var w = writer;
			writer = null;
			chain = chain.then(function () {
				try { w.releaseLock(); } catch (e) {}
			});
		}

		if (reader) {
			var r = reader;
			chain = chain.then(function () {
				return r.cancel().catch(function () {});
			});
		}

		return chain.then(function () {
			releaseReader();
			return p.close().catch(function () {});
		}).then(function () {
			closing = false;
			status.version = null;
			socket.emit(EV_BYE, { id: clientId() });
			if (status.state !== 'error') { setStatus('idle', ''); }
			render();
		});
	}

	//
	// --------------------------------------------------------- user actions
	//

	function chooseDevice() {
		if (!supported()) { render(); return; }

		navigator.serial.requestPort({}).then(function (p) {
			return close(true).then(function () { return open(p); });
		}).catch(function () { /* the picker was dismissed */ });
	}

	/* Re-opens a port the operator has already granted, without any prompt.
	   This is what makes navigation between RotorHazard pages harmless. */
	function autoConnect() {
		if (!supported() || port) { return; }

		// when the server itself is transmitting through a backpack on this
		// machine, the browser must not fight it for the same port
		if (serverState && serverState.server && serverState.server.connected) {
			return;
		}

		navigator.serial.getPorts().then(function (ports) {
			if (!ports || !ports.length) { return; }
			var pick = null;
			for (var i = 0; i < ports.length; i++) {
				if (matchesRemembered(ports[i])) { pick = ports[i]; break; }
			}
			if (!pick && ports.length === 1 && !ls(LS_DEVICE)) { pick = ports[0]; }
			if (pick) { open(pick); }
		}).catch(function () {});
	}

	/* Waits for the first state snapshot before auto-connecting, so the
	   server-holds-the-port case is known in time. */
	function scheduleAutoConnect() {
		var waited = 0;
		var timer = setInterval(function () {
			waited += 300;
			if (serverState || waited >= 1800) {
				clearInterval(timer);
				autoConnect();
			}
		}, 300);
	}

	function action(name) {
		socket.emit(EV_ACTION, { action: name });
	}

	//
	// ----------------------------------------------------------------- log
	//

	var logLines = [];
	function logLine(text) {
		logLines.push(text);
		if (logLines.length > 6) { logLines.shift(); }
		render();
	}

	//
	// ----------------------------------------------------------------- view
	//

	function ensureCss() {
		if (document.getElementById('ewb-css')) { return; }
		var link = document.createElement('link');
		link.id = 'ewb-css';
		link.rel = 'stylesheet';
		link.href = '/elrs_web_backpack/static/elrs_web_backpack.css';
		(document.head || document.documentElement).appendChild(link);
	}

	function el(tag, cls, html) {
		var e = document.createElement(tag);
		if (cls) { e.className = cls; }
		if (html != null) { e.innerHTML = html; }
		return e;
	}

	function esc(text) {
		return String(text == null ? '' : text)
			.replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;');
	}

	// theme: dark by default, light when the browser/OS prefers it — the
	// same auto behaviour our other plugins use
	var lightMq = window.matchMedia ? window.matchMedia('(prefers-color-scheme: light)') : null;
	function isLight() { return !!(lightMq && lightMq.matches); }
	if (lightMq && lightMq.addEventListener) {
		lightMq.addEventListener('change', function () { render(); });
	}

	function serverTx() {
		var srv = serverState && serverState.server;
		return (srv && srv.connected) ? srv : null;
	}

	function otherTransmitters() {
		if (!serverState || !serverState.clients) { return []; }
		var mine = clientId(), out = [];
		for (var i = 0; i < serverState.clients.length; i++) {
			if (serverState.clients[i].id !== mine) { out.push(serverState.clients[i]); }
		}
		return out;
	}

	function lamp() {
		if (status.state === 'open') { return 'ok'; }
		if (status.state === 'opening') { return 'busy'; }
		if (status.state === 'error') { return 'bad'; }
		// the server or another machine may be carrying the OSD even when
		// this one is not
		if (serverTx() || otherTransmitters().length) { return 'ok'; }
		if (!supported()) { return 'bad'; }
		return 'idle';
	}

	function statusText() {
		if (status.state === 'open') {
			return 'transmitting from this PC' + (status.detail ? ' — ' + status.detail : '');
		}
		if (status.state === 'opening') { return status.detail || 'connecting…'; }
		if (status.state === 'error') { return status.detail || 'error'; }

		var srv = serverTx();
		if (srv) { return 'transmitting from the server (' + srv.port + ')'; }

		var others = otherTransmitters();
		if (others.length) {
			var names = [];
			for (var i = 0; i < others.length; i++) { names.push(others[i].label); }
			return 'transmitting from ' + names.join(', ');
		}

		if (!supported()) { return 'Web Serial unavailable — see below'; }
		return 'no backpack transmitter connected';
	}

	// a secondary line: why the idle state is fine (e.g. the port is the
	// server's), shown under the main status
	function subText() {
		if (status.state === 'idle' && status.detail) { return status.detail; }
		return '';
	}

	// ------------------------------------------------------- settings panel

	var panel = null;

	function hideLoaderPanels() {
		// the script-loader panels on run/marshal/format are plumbing, not UI
		['run', 'marshal', 'format'].forEach(function (page) {
			var p = document.getElementById('ui-custom-ewb_load_' + page);
			if (p) { p.style.display = 'none'; }
		});
	}

	function renderSettingsPanel() {
		var host = document.getElementById('ewb-panel');
		if (!host) { return; }

		// RotorHazard rebuilds the whole custom-UI area whenever it pushes a
		// `ui` message, which detaches the panel we built last time
		if (!panel || panel.parentNode !== host) {
			panel = el('div', 'ewb');
			host.appendChild(panel);
		}
		panel.className = 'ewb' + (isLight() ? ' ewb-light' : '');

		var srv = serverTx();
		var version = (serverState && serverState.clients && serverState.clients.length
			&& serverState.clients[0].version)
			|| (srv && srv.version) || status.version;

		var html = '';
		html += '<div class="ewb-head">';
		html += '<span class="ewb-lamp ewb-' + lamp() + '"></span>';
		html += '<div class="ewb-title"><span class="ewb-spark">⇅</span> Transmitter</div>';
		html += '<div class="ewb-status">' + esc(statusText()) + '</div>';
		html += '</div>';

		html += '<div class="ewb-body">';

		if (!supported()) {
			html += unsupportedHtml();
		} else {
			html += '<div class="ewb-grid">';
			html += cell('Device', port ? (status.deviceLabel || '—')
				: (srv ? srv.port : '—'));
			html += cell('Firmware', version || '—');
			html += cell('Sent', fmtBytes(counters.tx));
			html += cell('Received', fmtBytes(counters.rx));
			html += '</div>';

			html += '<div class="ewb-btns">';
			if (port) {
				html += '<button class="ewb-b" data-act="disconnect">Disconnect</button>';
				html += '<button class="ewb-b" data-act="choose">Change device</button>';
			} else {
				html += '<button class="ewb-b ewb-primary" data-act="choose">Connect backpack…</button>';
			}
			html += '</div>';

			html += '<div class="ewb-btns">';
			html += '<button class="ewb-b" data-act="version">Read version</button>';
			html += '<button class="ewb-b" data-act="bind">Bind mode</button>';
			html += '<button class="ewb-b" data-act="wifi">WiFi mode</button>';
			html += '<button class="ewb-b" data-act="test_osd">Test bound OSD</button>';
			html += '<button class="ewb-b" data-act="test_pilots">Radio check to heat</button>';
			html += '</div>';

			html += '<div class="ewb-name">';
			html += '<label>Transmitter name <input class="ewb-input" type="text" value="'
				+ esc(clientName()) + '" maxlength="24"></label>';
			html += '</div>';
		}

		var notes = [];
		var sub = subText();
		if (sub) { notes.push(esc(sub)); }
		var others = otherTransmitters();
		if (others.length && (port || srv)) {
			var names = [];
			for (var i = 0; i < others.length; i++) { names.push(esc(others[i].label)); }
			notes.push('Also transmitting: ' + names.join(', '));
		}
		for (var n = 0; n < notes.length; n++) {
			html += '<div class="ewb-note">' + notes[n] + '</div>';
		}

		if (logLines.length) {
			html += '<div class="ewb-log">' + esc(logLines.join('\n')) + '</div>';
		}

		html += '</div>';

		panel.innerHTML = html;
		bind(panel);
	}

	function cell(name, value) {
		return '<div class="ewb-cell"><span class="ewb-k">' + esc(name)
			+ '</span><span class="ewb-v">' + esc(value) + '</span></div>';
	}

	function unsupportedHtml() {
		var origin = location.origin;
		var why = window.isSecureContext
			? 'This browser does not implement the Web Serial API. Use Chrome, Edge or Opera on a desktop.'
			: 'The Web Serial API is only offered to pages in a secure context, and this page is plain http.';

		return '<div class="ewb-warn">'
			+ '<p>' + esc(why) + '</p>'
			+ '<p>Two ways to get a secure context for <code>' + esc(origin) + '</code>:</p>'
			+ '<ol>'
			+ '<li>Open <code>chrome://flags/#unsafely-treat-insecure-origin-as-secure</code>, '
			+ 'add <code>' + esc(origin) + '</code>, set the flag to <b>Enabled</b> and relaunch Chrome.</li>'
			+ '<li>Or reach the timer through a tunnel and use <code>http://localhost:5000</code>, '
			+ 'which is always a secure context: '
			+ '<code>ssh -N -L 5000:localhost:5000 pi@' + esc(location.hostname) + '</code></li>'
			+ '</ol></div>';
	}

	// ---------------------------------------------------------- run page card

	var card = null;
	// collapsed by default, like our other plugin panels; expanding is
	// session-only
	var cardOpen = false;

	function onRunPage() { return !!document.getElementById('leaderboard'); }

	// shared dock for our plugin panels above the pilot table (created by
	// whichever of our plugins loads first — same helper ships in each)
	function dock() {
		var d = document.getElementById('rh-plugin-dock');
		if (d) { return d; }
		var anchor = document.getElementById('leaderboard');
		if (!anchor || !anchor.parentNode) { return null; }
		d = el('div', 'rh-plugin-dock');
		d.id = 'rh-plugin-dock';
		anchor.parentNode.insertBefore(d, anchor);
		return d;
	}

	function renderCard() {
		if (!onRunPage()) { return; }

		if (!card || !card.parentNode) {
			if (!card) {
				card = el('div', 'rh-ewb');
				card.id = 'rh-ewb';
			}
			var d = dock();
			if (d) { d.appendChild(card); }
			else if (document.body) { document.body.insertBefore(card, document.body.firstChild); }
		}

		card.className = 'rh-ewb'
			+ (isLight() ? ' rh-ewb-light' : '')
			+ (cardOpen ? '' : ' rh-ewb-collapsed');

		var count = otherTransmitters().length + (port ? 1 : 0) + (serverTx() ? 1 : 0);
		var summary = statusText();
		if (count > 1) { summary += ' · ' + count + ' transmitters'; }

		var html = '<div class="rh-ewb-head">'
			+ '<span class="rh-ewb-chev">' + (cardOpen ? '▾' : '▸') + '</span>'
			+ '<span class="ewb-lamp ewb-' + lamp() + '"></span>'
			+ '<div class="rh-ewb-title"><span class="rh-ewb-spark">⇅</span> ELRS Backpack</div>'
			+ '<div class="rh-ewb-headsum">' + esc(summary) + '</div>'
			+ '</div>';

		html += '<div class="rh-ewb-body">';
		html += '<div class="rh-ewb-status">' + esc(statusText())
			+ (port ? ' · ' + fmtBytes(counters.tx) + ' sent' : '') + '</div>';
		var sub = subText();
		if (sub) { html += '<div class="rh-ewb-sub">' + esc(sub) + '</div>'; }
		html += '<div class="rh-ewb-foot">';
		if (port) {
			html += '<button class="ewb-b" data-act="disconnect">Disconnect</button>';
		} else if (supported() && !serverTx()) {
			html += '<button class="ewb-b ewb-primary" data-act="choose">Connect backpack…</button>';
		}
		html += '<button class="ewb-b" data-act="test_pilots">Radio check</button>';
		html += '</div></div>';

		card.innerHTML = html;
		card.querySelector('.rh-ewb-head').addEventListener('click', function (e) {
			if (e.target.closest('button, input')) { return; }
			cardOpen = !cardOpen;
			render();
		});
		bind(card);
	}

	function bind(root) {
		var buttons = root.querySelectorAll('button[data-act]');
		for (var i = 0; i < buttons.length; i++) {
			buttons[i].addEventListener('click', onButton);
		}
		var input = root.querySelector('.ewb-input');
		if (input) {
			input.addEventListener('change', function () {
				ls(LS_NAME, input.value.trim() || 'operator PC');
				if (port) {
					socket.emit(EV_PING, { id: clientId(), label: label() });
				}
			});
		}
	}

	function onButton(event) {
		var act = event.currentTarget.getAttribute('data-act');
		if (act === 'choose') { chooseDevice(); return; }
		if (act === 'disconnect') { close(false); return; }
		action(act);
	}

	var renderQueued = false;
	function render() {
		if (renderQueued) { return; }
		renderQueued = true;
		setTimeout(function () {
			renderQueued = false;
			ensureCss();
			hideLoaderPanels();
			try { renderSettingsPanel(); } catch (e) {}
			try { renderCard(); } catch (e) {}
		}, 0);
	}

	//
	// ------------------------------------------------------------ socket io
	//

	socket.on(EV_TX, function (data) {
		if (!port || !data || !data.d) { return; }
		write(fromBase64(data.d));
	});

	socket.on(EV_STATE, function (data) {
		serverState = data;
		// a version answer flowing through this browser proves the device is
		// a live backpack — retract any "no MSP answer" warning
		if (port && status.detail && serverState && serverState.clients) {
			for (var i = 0; i < serverState.clients.length; i++) {
				var c = serverState.clients[i];
				if (c.id === clientId() && c.version) { status.detail = ''; break; }
			}
		}
		render();
	});

	socket.on('connect', function () {
		socket.emit(EV_GET_STATE, {});
		if (port) {
			socket.emit(EV_HELLO, { id: clientId(), label: label() });
		}
	});

	// RotorHazard re-renders its custom panels on this message, so whatever we
	// drew has to be drawn again
	socket.on('ui', function () { render(); });

	//
	// -------------------------------------------------------------- startup
	//

	if (supported()) {
		navigator.serial.addEventListener('disconnect', function (event) {
			if (port && event.target === port) {
				setStatus('error', 'the backpack was unplugged');
				close(true);
			}
		});
	}

	window.addEventListener('pagehide', function () {
		// best effort: the socket may not survive long enough to be heard,
		// which is why the server also times clients out
		if (port) { socket.emit(EV_BYE, { id: clientId() }); }
	});

	function boot() {
		render();
		scheduleAutoConnect();
		// panels arrive in a socket message, so the host element can appear
		// well after this script ran; the slow tick afterwards is a safety net
		// for any redraw we did not hear about
		var tries = 0;
		var poll = setInterval(function () {
			tries++;
			if (document.getElementById('ewb-panel') || onRunPage()) { render(); }
			if (tries === 20) {
				clearInterval(poll);
				setInterval(render, 5000);
			}
		}, 500);
	}

	if (document.readyState === 'loading') {
		document.addEventListener('DOMContentLoaded', boot);
	} else {
		boot();
	}
})();

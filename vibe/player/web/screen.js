/* WEESvibe screen renderer (Xibo-style layouts: zones that cycle widgets).
 * On the box: polls the local player for state.json (which layout is live, local media URLs,
 * widget data, now playing) and posts proof of play back to it.
 * In WSS preview: reads a fixed state from <script id="vibe-preview" type="application/json">. */
(function () {
  "use strict";
  var stage = document.getElementById("stage");
  var previewEl = document.getElementById("vibe-preview");
  var PREVIEW = previewEl ? JSON.parse(previewEl.textContent) : null;
  var state = PREVIEW || {};
  var current = null;        // {key, canvas, runners}
  var liveUpdaters = [];     // functions refreshed every second (clock, countdown, now playing, data)
  var mvZone = null;         // the layout's "music video" zone, if it has one
  var mvKey = null, mvStarted = null, mvLayout = null;

  function el(tag, cls, text) {
    var e = document.createElement(tag);
    if (cls) e.className = cls;
    if (text != null) e.textContent = text;
    return e;
  }
  function px(base, pct) { return Math.max(8, Math.round(base * pct / 100)); }
  function mediaUrl(id) { return id != null && state.media ? state.media[String(id)] : null; }
  function proof(item) {
    if (PREVIEW) return;
    try { navigator.sendBeacon ? navigator.sendBeacon("proof", JSON.stringify(item))
                               : fetch("proof", {method: "POST", body: JSON.stringify(item)}); } catch (e) {}
  }

  // --- widgets ------------------------------------------------------------------------
  // Shrink a widget's text until it fits its zone (no clipped clocks/prices on narrow zones).
  function fitText(node, box) {
    if (!node.isConnected) return;
    var base = parseFloat(node.dataset.base || node.style.fontSize) || 16, size = base;
    node.dataset.base = base;
    node.style.fontSize = size + "px";
    for (var n = 0; n < 40 && (node.scrollWidth > box.clientWidth + 1 || node.scrollHeight > box.clientHeight + 1) && size > 8; n++) {
      size *= 0.92; node.style.fontSize = size + "px";
    }
  }

  function styleText(node, o, region) {
    node.style.color = o.color || "#ffffff";
    node.style.background = o.background || "transparent";
    node.style.textAlign = o.align || "center";
    node.style.fontSize = px(region.h, o.size || 18) + "px";
    if (o.bold) node.style.fontWeight = "700";
  }

  function fmtTime(d, o) {
    var h = d.getHours(), m = ("0" + d.getMinutes()).slice(-2);
    if (o.format === "12") { var ap = h >= 12 ? "pm" : "am"; h = h % 12 || 12; return h + ":" + m + ap; }
    return ("0" + h).slice(-2) + ":" + m;
  }

  function buildWidget(w, region) {
    var o = w.options || {};
    var box = el("div", "w fade" + (o.fit === "contain" ? " contain" : ""));
    var done = null;   // set to a function(cb) for widgets that end themselves (videos)
    switch (w.kind) {
      case "image": {
        var src = mediaUrl(w.media);
        if (src) { var img = el("img"); img.src = src; box.appendChild(img); }
        break;
      }
      case "video": {
        var v = el("video"); v.src = mediaUrl(w.media) || ""; v.muted = true; v.autoplay = true; v.playsInline = true;
        v.loop = !!o.loop; box.appendChild(v);
        if (!w.duration && !o.loop) done = function (cb) { v.onended = cb; v.onerror = cb; };
        break;
      }
      case "text": {
        var t = el("div", "txt", o.text || ""); styleText(t, o, region); box.appendChild(t);
        liveUpdaters.push(function () { fitText(t, box); }); break;
      }
      case "ticker": case "rss": {
        var tk = el("div", "ticker"); styleText(tk, o, region);
        var span = el("span"); tk.appendChild(span); box.appendChild(tk);
        var upd = function () {
          var items = w.kind === "rss" ? (((state.data || {})[w.id] || {}).items || []) : String(o.text || "").split("\n");
          var s = items.filter(Boolean).join("   •   ");
          if (span.textContent !== s) {
            span.textContent = s;
            span.style.animationDuration = Math.max(10, s.length / (o.speed || 8)) + "s";
          }
        };
        upd(); liveUpdaters.push(upd); break;
      }
      case "clock": {
        var c = el("div", "clock"); styleText(c, o, region);
        var tt = el("div", "t"), dd = el("div", "d"); c.appendChild(tt);
        if (o.show_date !== false) c.appendChild(dd);
        dd.style.fontSize = "45%";
        var uc = function () {
          var d = new Date(); tt.textContent = fmtTime(d, o);
          dd.textContent = d.toLocaleDateString("en-GB", {weekday: "long", day: "numeric", month: "long"});
        };
        box.appendChild(c); uc(); liveUpdaters.push(function () { uc(); fitText(c, box); }); break;
      }
      case "countdown": {
        var cd = el("div", "cd"); styleText(cd, o, region);
        var lab = el("div", "", o.label || ""), n = el("div", "n"); cd.appendChild(lab); cd.appendChild(n);
        var ucd = function () {
          var ms = new Date(o.target).getTime() - Date.now();
          if (!(ms > 0)) { n.textContent = o.done_text || "Now!"; return; }
          var s = Math.floor(ms / 1000), dys = Math.floor(s / 86400), hrs = Math.floor(s % 86400 / 3600),
              mns = Math.floor(s % 3600 / 60), scs = s % 60;
          n.textContent = (dys ? dys + "d " : "") + ("0" + hrs).slice(-2) + ":" + ("0" + mns).slice(-2) + ":" + ("0" + scs).slice(-2);
        };
        box.appendChild(cd); ucd(); liveUpdaters.push(function () { ucd(); fitText(cd, box); }); break;
      }
      case "weather": {
        var wx = el("div", "wx"); styleText(wx, o, region);
        var now = el("div", "now"), place = el("div", "", o.place || ""), days = el("div", "days");
        days.style.fontSize = "45%"; place.style.fontSize = "45%";
        wx.appendChild(place); wx.appendChild(now); wx.appendChild(days);
        var uw = function () {
          var d = (state.data || {})[w.id];
          if (!d) { now.textContent = "–"; return; }
          now.textContent = d.temp + "°  " + d.summary;
          days.textContent = "";
          (d.days || []).slice(0, 3).forEach(function (x) {
            var dn = new Date(x.date).toLocaleDateString("en-GB", {weekday: "short"});
            days.appendChild(el("div", "", dn + "  " + x.max + "°/" + x.min + "°"));
          });
        };
        box.appendChild(wx); uw(); liveUpdaters.push(function () { uw(); fitText(wx, box); }); break;
      }
      case "musicvideo": {
        var holder = el("div", "mvzone"); holder.style.cssText = "position:absolute;inset:0;background:#000";
        if (PREVIEW) { var lbl = el("div", "txt", "🎬 Music video plays here"); lbl.style.cssText = "color:#888;text-align:center;font-size:" + px(region.h, 8) + "px;position:absolute;top:45%"; holder.appendChild(lbl); }
        box.appendChild(holder); mvZone = holder; mvKey = null;   // re-attach the current video here
        break;
      }
      case "nowplaying": {
        var np = el("div", "np txt"); styleText(np, o, region);
        var l1 = el("div", "lab", o.label || "Now playing"), l2 = el("div", "ti"), l3 = el("div", "");
        l1.style.fontSize = "45%"; np.appendChild(l1); np.appendChild(l2); np.appendChild(l3);
        var un = function () {
          var p = state.nowplaying || {};
          l2.textContent = p.title || ""; l3.textContent = p.artist || "";
          box.style.visibility = p.title ? "visible" : "hidden";
        };
        box.appendChild(np); un(); liveUpdaters.push(function () { un(); fitText(np, box); }); break;
      }
      case "webpage": {
        var f = el("iframe"); f.src = o.url || "about:blank"; f.setAttribute("sandbox", "allow-scripts allow-same-origin");
        box.appendChild(f); break;
      }
      case "stream": {
        var sv = el("video"); sv.muted = !o.audio; sv.autoplay = true; sv.playsInline = true; box.appendChild(sv);
        var url = (state.streams || {})[w.id] || w.stream || "";
        if (/\.m3u8(\?|$)/.test(url) && window.Hls && Hls.isSupported() && !sv.canPlayType("application/vnd.apple.mpegurl")) {
          var hls = new Hls({liveDurationInfinity: true}); hls.loadSource(url); hls.attachMedia(sv);
          box._cleanup = function () { hls.destroy(); };
        } else if (/^rtsp:/i.test(url)) {
          box.appendChild(el("div", "txt", PREVIEW ? "Camera (RTSP) — shows live on the box" : "Connecting camera…"));
        } else { sv.src = url; }
        break;
      }
    }
    return {node: box, done: done};
  }

  // --- regions cycle their widgets -----------------------------------------------------
  function runRegion(r, canvasW, canvasH, layoutId) {
    var node = el("div", "region");
    node.style.left = r.left + "%"; node.style.top = r.top + "%";
    node.style.width = r.width + "%"; node.style.height = r.height + "%"; node.style.zIndex = r.z || 0;
    var dims = {w: canvasW * r.width / 100, h: canvasH * r.height / 100};
    var widgets = r.widgets || [], i = -1, timer = null, live = null, started = null, stopped = false;
    function next() {
      if (stopped || !widgets.length) return;
      if (live) {
        proof({layout: layoutId, widget: widgets[i].id, media: widgets[i].media, label: widgets[i].kind,
               started_at: started.toISOString(), seconds: Math.round((Date.now() - started) / 1000)});
        if (widgets.length === 1 && widgets[i].kind !== "video") { started = new Date(); schedule(widgets[i], live); return; }
        if (widgets[i].kind === "musicvideo") { started = new Date(); schedule(widgets[i], live); return; }
        if (live.node._cleanup) live.node._cleanup();
        node.removeChild(live.node);
      }
      i = (i + 1) % widgets.length;
      live = buildWidget(widgets[i], dims);
      started = new Date();
      node.appendChild(live.node);
      schedule(widgets[i], live);
    }
    function schedule(w, built) {
      clearTimeout(timer);
      if (w.kind === "musicvideo" && widgets.length === 1) return;     // the music video zone stays put
      if (built.done) { built.done(next); timer = setTimeout(next, 30 * 60 * 1000); }   // safety cap for videos
      else timer = setTimeout(next, Math.max(3, w.duration || 10) * 1000);
    }
    next();
    return {node: node, stop: function () { stopped = true; clearTimeout(timer); if (live && live.node._cleanup) live.node._cleanup(); }};
  }

  // Draw the layout at its design size, scaled to fit the screen and centred (letterboxed).
  function fit(canvas, lw, lh) {
    var s = Math.min(stage.clientWidth / lw, stage.clientHeight / lh);
    canvas.style.width = lw + "px"; canvas.style.height = lh + "px";
    canvas.style.marginLeft = (-lw * s / 2) + "px"; canvas.style.marginTop = (-lh * s / 2) + "px";
    canvas.style.transform = "scale(" + s + ")";
  }

  function show(layout, key) {
    if (current) { current.runners.forEach(function (r) { r.stop(); }); stage.removeChild(current.canvas); }
    mvZone = null; mvKey = null;
    liveUpdaters = [];
    current = null;
    if (!layout) { document.getElementById("idle").style.display = "block"; return; }
    document.getElementById("idle").style.display = "none";
    var canvas = el("div", "canvas");
    canvas.style.background = layout.background || "#000";
    var bg = mediaUrl(layout.background_media);
    if (bg) { canvas.style.backgroundImage = "url('" + bg + "')"; canvas.style.backgroundSize = "cover"; }
    var runners = (layout.regions || []).map(function (r) {
      var run = runRegion(r, layout.width, layout.height, layout.id); canvas.appendChild(run.node); return run;
    });
    stage.appendChild(canvas);
    fit(canvas, layout.width || 1920, layout.height || 1080);
    current = {key: key, canvas: canvas, runners: runners, layout: layout};
  }

  window.addEventListener("resize", function () { if (current) fit(current.canvas, current.layout.width, current.layout.height); });
  setInterval(function () { liveUpdaters.forEach(function (f) { try { f(); } catch (e) {} }); }, 1000);

  // --- music videos (from the music schedule): play with sound in the layout's music-video zone,
  // or full screen above everything when the layout has no such zone (or there's no layout).
  var mvEl = null;
  function musicVideo(mv) {
    var overlay = document.getElementById("mvfull");
    if (!mv) {
      if (mvEl) { mvEl.pause(); mvEl.remove(); mvEl = null; }
      if (overlay) overlay.style.display = "none";
      mvKey = null; return;
    }
    var host = mvZone;
    if (!host) {
      if (!overlay) { overlay = el("div"); overlay.id = "mvfull"; overlay.style.cssText = "position:absolute;inset:0;z-index:50;background:#000"; stage.appendChild(overlay); }
      overlay.style.display = "block"; host = overlay;
    } else if (overlay) { overlay.style.display = "none"; }
    if (mvKey !== mv.key || !mvEl || mvEl.parentNode !== host) {
      if (mvEl && mvKey !== null && mvKey !== mv.key) {
        proof({layout: current && current.layout ? current.layout.id : null, label: "music video " + (mvEl.dataset.title || ""),
               started_at: mvStarted.toISOString(), seconds: Math.round((Date.now() - mvStarted) / 1000)});
      }
      if (mvEl) { mvEl.pause(); mvEl.remove(); }
      mvEl = el("video"); mvEl.autoplay = true; mvEl.playsInline = true; mvEl.style.cssText = "width:100%;height:100%;object-fit:contain;background:#000";
      mvEl.src = mv.src; mvEl.dataset.title = mv.title || "";
      var key = mv.key;
      mvEl.onended = mvEl.onerror = function () {
        fetch("videoended", {method: "POST", body: JSON.stringify({key: key})}).catch(function () {});
      };
      host.appendChild(mvEl);
      if (mvKey !== mv.key) mvStarted = new Date();
      mvKey = mv.key;
      mvEl.play().catch(function () {});
    }
    var vol = Math.max(0, Math.min(1, mv.volume == null ? 1 : mv.volume));
    if (Math.abs(mvEl.volume - vol) > 0.01) mvEl.volume = vol;
  }

  if (PREVIEW) { show(state.layout, "preview"); return; }

  // A live game (bingo, wheel, quiz…) runs full-screen over everything, served by WSS.
  var gameEl = null, gameUrl = null;
  function gameOverlay(url) {
    if (url === gameUrl) return;
    gameUrl = url || null;
    if (gameEl) { gameEl.remove(); gameEl = null; }
    if (!url) return;
    gameEl = document.createElement("iframe");
    gameEl.src = url;
    gameEl.setAttribute("allow", "autoplay");
    gameEl.style.cssText = "position:fixed;inset:0;width:100vw;height:100vh;border:0;z-index:99999;background:#05060a";
    document.body.appendChild(gameEl);
  }

  function poll() {
    fetch("state.json", {cache: "no-store"}).then(function (r) { return r.json(); }).then(function (s) {
      state = s;
      if (!current || current.key !== s.key) show(s.layout, s.key);
      musicVideo(s.musicvideo);
      gameOverlay(s.game);
    }).catch(function () {}).then(function () { setTimeout(poll, 1000); });
  }
  poll();
})();

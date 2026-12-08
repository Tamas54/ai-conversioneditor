/* Kézfogás — a fogadóoldal szkriptje (app/handoff.py). ES5: var, XMLHttpRequest, nincs nyílfüggvény, fetch, Promise
   (kivéve, ha van), sablonszöveg. A felmérést a szerver kapja; ő dönt a létra szerint, a szkript csak megjelenít. */
(function () {
  var C = __CONFIG__;
  var T0 = (window.performance && performance.timing && performance.timing.navigationStart) || new Date().getTime();
  var reported = false, pv = "", errSent = false, current = null;
  var de = document.documentElement;

  function $(id) { return document.getElementById(id); }
  function now() { return new Date().getTime(); }
  function esc(s) { return String(s).replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;").replace(/"/g, "&quot;"); }
  function on(el, ev, fn) { if (el.addEventListener) { el.addEventListener(ev, fn, false); } else if (el.attachEvent) { el.attachEvent("on" + ev, fn); } }
  function xhr(method, url, body, cb) {
    var r;
    try { r = new XMLHttpRequest(); } catch (e) { if (cb) { cb(0, null); } return; }
    r.open(method, url, true);
    if (body) { r.setRequestHeader("Content-Type", "application/json"); }
    r.onreadystatechange = function () {
      if (r.readyState !== 4) { return; }
      var d = null;
      try { d = JSON.parse(r.responseText); } catch (e) { d = null; }
      if (cb) { cb(r.status, d); }
    };
    r.send(body ? JSON.stringify(body) : null);
  }
  function url(path, extra) { return C.base + path + (path.indexOf("?") < 0 ? "?" : "&") + "v=" + C.viewer + (extra || ""); }
  function event(kind, extra) {
    var b = { kind: kind }, k;
    for (k in extra) { if (extra.hasOwnProperty(k)) { b[k] = extra[k]; } }
    xhr("POST", url("/event"), b, null);
  }
  function firstShown() {
    if (reported) { return; }
    reported = true;
    clearTimeout(slowTimer);
    event("first_image", { t_ms: now() - T0, platform_version: pv });
  }
  function failed(detail) {
    if (errSent) { return; }
    errSent = true;
    event("error", { detail: detail });
    message("This didn't show up here.", "Try another way above — or download the file.");
  }
  function message(text, small) {
    $("stage").innerHTML = '<p id="msg">' + esc(text) + (small ? "<small>" + esc(small) + "</small>" : "") + "</p>";
  }

  // ---------- felmérés ----------
  function canPlay(t) {
    try { var v = document.createElement("video"); return v.canPlayType ? v.canPlayType(t) : ""; } catch (e) { return ""; }
  }
  function pdfViewer() {
    if (navigator.pdfViewerEnabled === true) { return true; }
    if (navigator.pdfViewerEnabled === false) { return false; }
    var m = navigator.mimeTypes;
    return !!(m && m["application/pdf"] && m["application/pdf"].enabledPlugin);
  }
  var probe = {
    platform: navigator.platform || "", lang: navigator.language || navigator.userLanguage || "",
    screen: [screen.width || 0, screen.height || 0], dpr: window.devicePixelRatio || 1,
    viewport: [window.innerWidth || de.clientWidth || 0, window.innerHeight || de.clientHeight || 0],
    touch: ("ontouchstart" in window) || (navigator.maxTouchPoints > 0), max_touch: navigator.maxTouchPoints || 0,
    pdf_viewer: pdfViewer(), ws: !!window.WebSocket, sse: !!window.EventSource,
    fullscreen: !!(de.requestFullscreen || de.webkitRequestFullscreen || de.msRequestFullscreen),
    cookies: !!navigator.cookieEnabled, es6: typeof Symbol !== "undefined", fetch: !!window.fetch,
    video: { h264: canPlay('video/mp4; codecs="avc1.42E01E"'), hevc: canPlay('video/mp4; codecs="hvc1.1.6.L93.B0"'),
             webm_vp9: canPlay('video/webm; codecs="vp9"'), av1: canPlay('video/mp4; codecs="av01.0.05M.08"') }
  };
  try {                         // Windows 11 / pontos változat: a kliens-tippekből (ha van), az első kép eseményével megy
    if (navigator.userAgentData && navigator.userAgentData.getHighEntropyValues) {
      navigator.userAgentData.getHighEntropyValues(["platformVersion"]).then(function (h) {
        pv = (h.platform || navigator.userAgentData.platform || "") + ";" + (h.platformVersion || "");
      });
    }
  } catch (e) { pv = ""; }

  // a képernyőhöz illő lapkép-szélesség (a szerver 640 / 1280 / 1920 px-et ad)
  var W = (function () {
    var px = Math.max(probe.viewport[0], 320) * Math.min(probe.dpr, 3);
    return px <= 700 ? 640 : (px <= 1400 ? 1280 : 1920);
  })();
  function page(n) { return url("/p/" + n + ".jpg", "&w=" + W); }

  // ---------- megjelenítések ----------
  function ways(d) {
    var h = "", i, o;
    for (i = 0; i < d.others.length; i++) {
      o = d.others[i];
      if (o.rendition !== "original") { h += '<a href="#" data-r="' + esc(o.rendition) + '">' + esc(o.label) + "</a>"; }
    }
    h += '<a href="' + url("/original") + '">Download</a>';
    $("ways").innerHTML = h;
    var links = $("ways").getElementsByTagName("a");
    for (i = 0; i < links.length; i++) {
      if (links[i].getAttribute("data-r")) {
        on(links[i], "click", (function (r) {
          return function (e) { if (e && e.preventDefault) { e.preventDefault(); } else { window.event.returnValue = false; }
            event("switch", { rendition: r }); show(d, r); };
        })(links[i].getAttribute("data-r")));
      }
    }
  }

  var slideKeys = null, idle = null;
  function show(d, rendition) {
    var r = rendition || d.rendition, st = $("stage");
    current = r;
    st.className = "";
    st.style.top = "";
    st.style.position = "";
    $("bar").className = "";
    $("count").className = "hide";
    if (slideKeys) { slideKeys.off = true; slideKeys = null; }
    if (r === "slides") { return slides(d, st); }
    if (r === "pages") { return pages(d, st); }
    if (r === "pdf_inline") {
      st.className = "full";
      st.style.top = "44px";
      st.innerHTML = '<iframe id="pdf" title="' + esc(d.label) + '" src="' + url("/doc.pdf") + '#view=FitH"></iframe>';
      on($("pdf"), "load", firstShown);
      return;
    }
    if (r === "pdf_link") {
      message("Open it in this browser's own PDF viewer.", d.label);
      $("msg").innerHTML += '<br><a class="btn" id="pdfl" href="' + url("/doc.pdf") + '">Open the PDF</a>';
      firstShown();
      return;
    }
    if (r === "image") {
      st.innerHTML = '<div class="solo"><img id="one" alt="' + esc(d.label) + '"></div>';
      on($("one"), "load", firstShown);
      on($("one"), "error", function () { failed("image did not load"); });
      $("one").src = url("/image");
      return;
    }
    message("This kind of file can't be shown in a browser yet.", "Download it to open it on this computer.");
    $("msg").innerHTML += '<br><a class="btn" href="' + url("/original") + '">Download ' + esc(d.label) + "</a>";
    firstShown();
  }

  function pages(d, st) {
    var h = '<div class="pages' + (d.aspect && d.aspect < 1 ? " portrait" : "") + '">', n;
    for (n = 1; n <= d.pages; n++) { h += '<img id="pg' + n + '" alt="Page ' + n + " of " + d.pages + '">'; }
    st.innerHTML = h + "</div>";
    st.style.position = "static";
    var next = 1;
    function load() {                     // sorban: az első kép a lehető leghamarabb, a többi utána
      if (next > d.pages) { return; }
      var img = $("pg" + next), mine = next;
      next++;
      on(img, "load", function () { if (mine === 1) { firstShown(); } load(); });
      on(img, "error", function () { if (mine === 1) { failed("page 1 did not load"); } load(); });
      img.src = page(mine);
    }
    load(); load();
  }

  function slides(d, st) {
    var n = 1, cache = {}, keys = { off: false };
    slideKeys = keys;
    st.className = "full";
    st.innerHTML = '<div id="slide"><img id="sl" alt=""></div>';
    var img = $("sl"), count = $("count");
    count.className = "";
    on(img, "load", function () { firstShown(); });
    on(img, "error", function () { if (!reported) { failed("slide 1 did not load"); } });
    function pre(k) { if (k >= 1 && k <= d.pages && !cache[k]) { cache[k] = new Image(); cache[k].src = page(k); } }
    function go(k) {
      if (k < 1 || k > d.pages) { return; }
      n = k;
      img.src = page(n);
      img.alt = "Slide " + n + " of " + d.pages;
      count.innerHTML = n + " / " + d.pages;
      pre(n + 1); pre(n + 2); pre(n - 1);
    }
    function wake() {                      // a sáv eltűnik, ha nem mozdul semmi (kivetítőn ne takarjon)
      $("bar").className = "";
      clearTimeout(idle);
      idle = setTimeout(function () { if (current === "slides") { $("bar").className = "away"; } }, 3000);
    }
    on(document, "keydown", function (e) {
      if (keys.off) { return; }
      var k = (e || window.event).keyCode;
      if (k === 39 || k === 34 || k === 40 || k === 32 || k === 13) { go(n + 1); }
      else if (k === 37 || k === 33 || k === 38 || k === 8) { go(n - 1); }
      else if (k === 36) { go(1); }
      else if (k === 35) { go(d.pages); }
      else if (k === 70) { full(); }
      else { return; }
      if (e && e.preventDefault) { e.preventDefault(); }
      wake();
    });
    on($("slide"), "click", function (e) {
      if (keys.off) { return; }
      var x = (e || window.event).clientX, w = window.innerWidth || de.clientWidth;
      if (x < w / 3) { go(n - 1); } else { go(n + 1); }
      wake();
    });
    var tx = null;
    on($("slide"), "touchstart", function (e) { tx = e.touches && e.touches[0] ? e.touches[0].clientX : null; });
    on($("slide"), "touchend", function (e) {
      if (tx === null || !e.changedTouches || !e.changedTouches[0]) { return; }
      var dx = e.changedTouches[0].clientX - tx;
      if (dx < -40) { go(n + 1); } else if (dx > 40) { go(n - 1); }
      tx = null;
    });
    on(document, "mousemove", wake);
    go(1);
    wake();
  }

  function full() {
    var f = de.requestFullscreen || de.webkitRequestFullscreen || de.msRequestFullscreen;
    if (f) { try { f.call(de); } catch (e) { return; } }
  }

  // ---------- indulás ----------
  var slowTimer = setTimeout(function () {       // 12 mp alatt sem látszik semmi: a képes változat (JS nélkül is megy)
    if (!reported) { location.replace(C.base + "?simple=1&v=" + C.viewer); }
  }, 12000);
  window.onerror = function (m) { if (!reported) { event("error", { detail: "script: " + String(m).slice(0, 200) }); } };

  xhr("POST", url("/probe"), probe, function (status, d) {
    if (status !== 200 || !d || !d.rendition) {
      if (status === 410 || status === 404) { message((d && d.detail) || "This code has ended.", "Ask for a new code."); return; }
      location.replace(C.base + "?simple=1&v=" + C.viewer);
      return;
    }
    C.viewer = d.viewer || C.viewer;
    ways(d);
    show(d);
  });
})();

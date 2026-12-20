// A recordable CD you can spin. Drawn to scale (a 120 mm disc), burned about two thirds of the way.
// The parts that turn with the disc (dye, burn edge, etched text) are painted once into a texture;
// the light (rainbow and glare) is painted on top each frame, fixed to the light, the way a real
// disc's reflection stays put while the disc turns under it.
(function () {
  "use strict";
  var canvas = document.getElementById("disc");
  if (!canvas || !canvas.getContext) return;
  var ctx = canvas.getContext("2d");
  var reduce = window.matchMedia && window.matchMedia("(prefers-reduced-motion: reduce)").matches;

  // Radii in millimetres, from the Red Book layout.
  var MM = { outer: 60, rim: 58.6, dataOut: 58, burned: 44.5, dataIn: 23, mirrorIn: 16.6, stack: 16.6, hubIn: 7.5 };

  var size = 0, dpr = 1, R = 0, texture = null;
  var angle = 0, vel = reduce ? 0 : 0.35;      // radians per second
  var idle = reduce ? 0 : 0.35;                 // slow turn when left alone
  var tiltX = 0, tiltY = 0, tX = 0, tY = 0;     // degrees, current and target
  var dragging = false, lastA = 0, lastT = 0, samples = [];

  function mm(v) { return (v / MM.outer) * R; }

  function resize() {
    var css = canvas.getBoundingClientRect().width || 460;
    dpr = Math.min(window.devicePixelRatio || 1, 2);
    size = Math.round(css * dpr);
    shown = size;
    canvas.width = canvas.height = size;
    R = size / 2 - 2 * dpr;
    texture = paintTexture();
    paintLight();
  }

  function ring(c, r0, r1) {
    c.beginPath();
    c.arc(0, 0, r1, 0, Math.PI * 2);
    c.arc(0, 0, r0, 0, Math.PI * 2, true);
  }

  // Everything that turns with the disc.
  function paintTexture() {
    var t = document.createElement("canvas");
    t.width = t.height = size;
    var c = t.getContext("2d");
    c.translate(size / 2, size / 2);

    // Dye layer over the reflective silver: a pale gold-green, like phthalocyanine CD-Rs.
    var dye = c.createRadialGradient(0, 0, mm(MM.dataIn), 0, 0, mm(MM.dataOut));
    dye.addColorStop(0, "#d9d6c3");
    dye.addColorStop(0.5, "#cfcbb2");
    dye.addColorStop(1, "#d6d3c0");
    ring(c, mm(MM.dataIn), mm(MM.dataOut));
    c.fillStyle = dye;
    c.fill("evenodd");

    // The burned part: written dye is darker, slightly warmer, with a soft edge where writing stopped.
    var burn = c.createRadialGradient(0, 0, mm(MM.dataIn), 0, 0, mm(MM.burned + 0.6));
    burn.addColorStop(0, "rgba(120, 104, 70, 0.30)");
    burn.addColorStop(0.92, "rgba(110, 92, 58, 0.34)");
    burn.addColorStop(1, "rgba(110, 92, 58, 0)");
    ring(c, mm(MM.dataIn + 0.4), mm(MM.burned + 0.6));
    c.fillStyle = burn;
    c.fill("evenodd");

    // Fine track texture: many faint rings, a few stronger ones where a session or a pause sits.
    c.lineWidth = Math.max(0.5, dpr * 0.5);
    for (var r = MM.dataIn + 0.3; r < MM.dataOut; r += 0.22) {
      var a = 0.025 + 0.02 * Math.sin(r * 7.3) * Math.sin(r * 1.7);
      c.strokeStyle = "rgba(70, 60, 40," + Math.max(0.008, a).toFixed(3) + ")";
      c.beginPath(); c.arc(0, 0, mm(r), 0, Math.PI * 2); c.stroke();
    }
    [MM.dataIn + 0.4, 31.2, MM.burned].forEach(function (rr, i) {
      c.strokeStyle = i === 2 ? "rgba(90, 70, 40, 0.45)" : "rgba(90, 75, 50, 0.18)";
      c.lineWidth = dpr * (i === 2 ? 1.1 : 0.8);
      c.beginPath(); c.arc(0, 0, mm(rr), 0, Math.PI * 2); c.stroke();
    });

    // A few specks of dust and a faint arc scratch, so you can see it turn.
    var seed = 7;
    function rnd() { seed = (seed * 16807) % 2147483647; return seed / 2147483647; }
    for (var i = 0; i < 26; i++) {
      var rr2 = mm(MM.dataIn + rnd() * (MM.dataOut - MM.dataIn)), th = rnd() * Math.PI * 2;
      c.fillStyle = "rgba(255,255,255," + (0.25 + rnd() * 0.35).toFixed(2) + ")";
      c.beginPath(); c.arc(Math.cos(th) * rr2, Math.sin(th) * rr2, dpr * (0.4 + rnd() * 0.9), 0, Math.PI * 2); c.fill();
    }
    c.strokeStyle = "rgba(255,255,255,0.22)";
    c.lineWidth = dpr * 0.7;
    c.beginPath(); c.arc(mm(4), mm(-2), mm(41), -0.5, 0.15); c.stroke();

    // Mirror band: bare metal, with the moulding text etched into it.
    var metal = c.createRadialGradient(0, 0, mm(MM.mirrorIn), 0, 0, mm(MM.dataIn));
    metal.addColorStop(0, "#c9cbd0");
    metal.addColorStop(0.5, "#eef0f3");
    metal.addColorStop(1, "#b9bcc2");
    ring(c, mm(MM.mirrorIn), mm(MM.dataIn));
    c.fillStyle = metal;
    c.fill("evenodd");
    c.strokeStyle = "rgba(0,0,0,0.18)"; c.lineWidth = dpr * 0.6;
    c.beginPath(); c.arc(0, 0, mm(MM.dataIn), 0, Math.PI * 2); c.stroke();

    etch(c, "KILN 0.3.0  \u2022  CD-R 700MB 80MIN  \u2022  VERIFIED", mm(19.6), 0.2);
    etch(c, "2026 12 20  K 03 0A", mm(19.6), Math.PI + 0.35);

    // Clear polycarbonate hub with its stacking ring.
    ring(c, mm(MM.hubIn), mm(MM.mirrorIn));
    c.fillStyle = "rgba(235, 240, 245, 0.42)";
    c.fill("evenodd");
    c.strokeStyle = "rgba(255,255,255,0.75)"; c.lineWidth = dpr * 1.4;
    c.beginPath(); c.arc(0, 0, mm(13.6), 0, Math.PI * 2); c.stroke();
    c.strokeStyle = "rgba(0,0,0,0.12)"; c.lineWidth = dpr * 0.8;
    c.beginPath(); c.arc(0, 0, mm(13.0), 0, Math.PI * 2); c.stroke();
    c.beginPath(); c.arc(0, 0, mm(MM.hubIn), 0, Math.PI * 2); c.stroke();
    c.beginPath(); c.arc(0, 0, mm(MM.mirrorIn), 0, Math.PI * 2); c.stroke();

    // Clear outer rim.
    ring(c, mm(MM.dataOut), mm(MM.outer));
    c.fillStyle = "rgba(230, 236, 242, 0.5)";
    c.fill("evenodd");
    c.strokeStyle = "rgba(0,0,0,0.16)"; c.lineWidth = dpr * 0.8;
    c.beginPath(); c.arc(0, 0, mm(MM.outer) - dpr * 0.5, 0, Math.PI * 2); c.stroke();
    return t;
  }

  function etch(c, text, radius, start) {
    c.save();
    c.font = "600 " + Math.max(6, mm(1.55)).toFixed(1) + "px ui-monospace, monospace";
    c.fillStyle = "rgba(60, 64, 72, 0.55)";
    c.textBaseline = "middle";
    var a = start;
    for (var i = 0; i < text.length; i++) {
      var ch = text[i], w = c.measureText(ch).width + mm(0.25);
      c.save();
      c.rotate(a + w / (2 * radius));
      c.translate(0, -radius);
      c.fillText(ch, -c.measureText(ch).width / 2, 0);
      c.restore();
      a += w / radius;
    }
    c.restore();
  }

  // The light: fixed in space, so it slides over the turning disc. A disc is mostly a mirror:
  // two bright lobes along the light and two dark ones across it, with narrow rainbow fans beside
  // the bright lobes whose colours drift with the radius, as diffraction does. The whole pattern
  // only turns with the light, so it is painted once and rotated, not repainted every frame.
  var SPECTRUM = ["255,40,60", "255,140,0", "255,230,0", "40,220,80", "0,170,255", "90,60,255", "190,40,220"];
  var lightOver = null, lightScreen = null, hasConic = typeof ctx.createConicGradient === "function";

  function layer() {
    var l = document.createElement("canvas");
    l.width = l.height = size;
    var c = l.getContext("2d");
    c.translate(size / 2, size / 2);
    return { canvas: l, ctx: c };
  }
  function stops(g, list) { list.forEach(function (s) { g.addColorStop(s[0], s[1]); }); return g; }

  function paintLight() {
    if (!hasConic) { lightOver = lightScreen = null; return; }
    // Blended with "overlay": the mirror lobes and the rainbow.
    var o = layer(), c = o.ctx;
    c.save();
    ring(c, mm(MM.mirrorIn), mm(MM.dataOut));
    c.clip("evenodd");
    c.fillStyle = stops(c.createConicGradient(0, 0, 0), [
      [0, "rgba(255,255,255,0.75)"], [0.09, "rgba(255,255,255,0)"], [0.25, "rgba(20,18,30,0.55)"],
      [0.41, "rgba(255,255,255,0)"], [0.5, "rgba(255,255,255,0.65)"], [0.59, "rgba(255,255,255,0)"],
      [0.75, "rgba(20,18,30,0.5)"], [0.91, "rgba(255,255,255,0)"], [1, "rgba(255,255,255,0.75)"]]);
    c.fillRect(-R, -R, 2 * R, 2 * R);

    var steps = 70, r0 = MM.dataIn, r1 = MM.dataOut, width = 0.075, n = SPECTRUM.length;
    c.globalAlpha = 0.8;
    for (var i = 0; i < steps; i++) {
      var ra = r0 + (r1 - r0) * i / steps, rb = r0 + (r1 - r0) * (i + 1) / steps;
      var g = c.createConicGradient(0.2 + (i / (steps - 1)) * 0.22, 0, 0);
      g.addColorStop(0, "rgba(0,0,0,0)");
      for (var half = 0; half < 2; half++) {
        var base = half * 0.5 + 0.004;
        g.addColorStop(base, "rgba(" + SPECTRUM[0] + ",0)");
        for (var k = 0; k < n; k++) {
          var pos = (k + 0.5) / n, alpha = Math.pow(Math.sin(Math.PI * pos), 0.8);
          g.addColorStop(base + pos * width, "rgba(" + SPECTRUM[k] + "," + alpha.toFixed(3) + ")");
        }
        g.addColorStop(base + width, "rgba(" + SPECTRUM[n - 1] + ",0)");
      }
      g.addColorStop(1, "rgba(0,0,0,0)");
      c.fillStyle = g;
      ring(c, mm(ra), mm(rb) + 0.6);
      c.fill("evenodd");
    }
    c.restore();
    lightOver = o.canvas;

    // Blended with "screen": the glare streak and the clear plastic catching the light.
    var sc = layer(); c = sc.ctx;
    c.save();
    ring(c, mm(MM.mirrorIn), mm(MM.dataOut));
    c.clip("evenodd");
    c.fillStyle = stops(c.createConicGradient(-0.05, 0, 0), [
      [0, "rgba(255,255,255,0)"], [0.008, "rgba(255,255,255,0.9)"], [0.02, "rgba(255,255,255,0)"],
      [0.5, "rgba(255,255,255,0)"], [0.508, "rgba(255,255,255,0.6)"], [0.52, "rgba(255,255,255,0)"],
      [1, "rgba(255,255,255,0)"]]);
    c.fillRect(-R, -R, 2 * R, 2 * R);
    c.restore();
    c.fillStyle = stops(c.createConicGradient(0, 0, 0), [
      [0, "rgba(255,255,255,0.35)"], [0.12, "rgba(255,255,255,0)"], [0.5, "rgba(255,255,255,0.3)"],
      [0.62, "rgba(255,255,255,0)"], [1, "rgba(255,255,255,0.35)"]]);
    ring(c, mm(MM.hubIn), mm(MM.mirrorIn)); c.fill("evenodd");
    ring(c, mm(MM.dataOut), mm(MM.outer)); c.fill("evenodd");
    lightScreen = sc.canvas;
  }

  function draw() {
    ctx.setTransform(1, 0, 0, 1, 0, 0);
    ctx.clearRect(0, 0, size, size);
    ctx.translate(size / 2, size / 2);

    // Shadow under the disc, offset by the tilt.
    ctx.save();
    ctx.translate(tiltY * dpr * 0.9, R * 0.06 - tiltX * dpr * 0.9);
    var sh = ctx.createRadialGradient(0, 0, R * 0.7, 0, 0, R * 1.02);
    sh.addColorStop(0, "rgba(70, 40, 20, 0.20)");
    sh.addColorStop(1, "rgba(70, 40, 20, 0)");
    ctx.fillStyle = sh;
    ctx.beginPath(); ctx.arc(0, 0, R * 1.02, 0, Math.PI * 2); ctx.arc(0, 0, mm(MM.hubIn) * 1.4, 0, Math.PI * 2, true); ctx.fill("evenodd");
    ctx.restore();

    ctx.save();
    ctx.rotate(angle);
    ctx.drawImage(texture, -size / 2, -size / 2);
    ctx.restore();

    // The light comes from the top left; tilting the disc swings its reflection around
    // and catches more of it.
    if (!lightOver) return;
    var strength = Math.min(1, 0.35 + Math.hypot(tiltX, tiltY) / 22);
    ctx.save();
    ctx.rotate(-2.2 + tiltY * 0.045 - tiltX * 0.03);
    ctx.globalCompositeOperation = "overlay";
    ctx.globalAlpha = 0.6 + 0.4 * strength;
    ctx.drawImage(lightOver, -size / 2, -size / 2);
    ctx.globalCompositeOperation = "screen";
    ctx.globalAlpha = 0.4 + 0.5 * strength;
    ctx.drawImage(lightScreen, -size / 2, -size / 2);
    ctx.restore();
  }

  var prev = 0;
  function frame(now) {
    var dt = prev ? Math.min(0.05, (now - prev) / 1000) : 0;
    prev = now;
    if (!dragging) {
      // Momentum that eases back to the idle turn.
      vel += (idle - vel) * Math.min(1, dt * 0.9);
      angle += vel * dt;
    }
    tiltX += (tX - tiltX) * Math.min(1, dt * 6);
    tiltY += (tY - tiltY) * Math.min(1, dt * 6);
    canvas.style.transform = "perspective(1100px) rotateX(" + tiltX.toFixed(2) + "deg) rotateY(" + tiltY.toFixed(2) + "deg)";
    draw();
    if (visible) raf = requestAnimationFrame(frame);
  }

  function pointerAngle(e) {
    var b = canvas.getBoundingClientRect();
    return Math.atan2(e.clientY - (b.top + b.height / 2), e.clientX - (b.left + b.width / 2));
  }
  function wrap(d) { return Math.atan2(Math.sin(d), Math.cos(d)); }

  canvas.addEventListener("pointerdown", function (e) {
    dragging = true;
    try { canvas.setPointerCapture(e.pointerId); } catch (err) { /* already released */ }
    canvas.classList.add("grabbing");
    lastA = pointerAngle(e); lastT = performance.now(); samples = [];
    vel = 0;
  });
  canvas.addEventListener("pointermove", function (e) {
    if (!dragging) return;
    var a = pointerAngle(e), t = performance.now();
    var d = wrap(a - lastA);
    angle += d;
    samples.push({ d: d, dt: Math.max(1, t - lastT) });
    if (samples.length > 5) samples.shift();
    lastA = a; lastT = t;
  });
  function release() {
    if (!dragging) return;
    dragging = false;
    canvas.classList.remove("grabbing");
    var sd = 0, st = 0;
    samples.forEach(function (s) { sd += s.d; st += s.dt; });
    // Throw it: the speed you let go at, limited to what a drive would do.
    vel = st ? Math.max(-40, Math.min(40, (sd / st) * 1000)) : 0;
    if (performance.now() - lastT > 120) vel = 0;
  }
  canvas.addEventListener("pointerup", release);
  canvas.addEventListener("pointercancel", release);

  // Tilt toward the pointer anywhere over the hero, like turning a disc in your hand.
  var stage = canvas.closest(".hero") || document.body;
  stage.addEventListener("pointermove", function (e) {
    if (e.pointerType === "touch") return;
    var b = canvas.getBoundingClientRect();
    var nx = (e.clientX - (b.left + b.width / 2)) / (b.width * 0.9);
    var ny = (e.clientY - (b.top + b.height / 2)) / (b.height * 0.9);
    nx = Math.max(-1, Math.min(1, nx)); ny = Math.max(-1, Math.min(1, ny));
    tY = nx * 16; tX = -ny * 16;
  });
  stage.addEventListener("pointerleave", function () { tX = 0; tY = 0; });

  canvas.addEventListener("keydown", function (e) {
    if (e.key === "ArrowRight" || e.key === "ArrowUp") { vel += 3; e.preventDefault(); }
    if (e.key === "ArrowLeft" || e.key === "ArrowDown") { vel -= 3; e.preventDefault(); }
    if (e.key === " " || e.key === "Enter") { vel = vel > 1 ? 0 : 12; e.preventDefault(); }
  });

  var visible = true, raf = 0;
  if ("IntersectionObserver" in window) {
    new IntersectionObserver(function (entries) {
      var v = entries[0].isIntersecting;
      if (v && !visible) { visible = true; prev = 0; raf = requestAnimationFrame(frame); }
      visible = v;
    }).observe(canvas);
  }
  var shown = 0;
  function refit() {
    var w = Math.round((canvas.getBoundingClientRect().width || 0) * Math.min(window.devicePixelRatio || 1, 2));
    if (w && w !== shown) { shown = w; resize(); draw(); }
  }
  if ("ResizeObserver" in window) new ResizeObserver(refit).observe(canvas);
  else window.addEventListener("resize", refit);
  resize();
  raf = requestAnimationFrame(frame);
})();

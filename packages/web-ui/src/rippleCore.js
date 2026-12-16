const rippleCore = (function () {
  const RIPPLE = {
    fontSize: 10,
    cellWidth: 7,
    cellHeight: 15,
    changeRate: 2,
    digitRatio: 0.3,
    cloudScale: 100,
    cloudCoverage: 1,
    cloudSoftness: 0.1,
    cloudDrift: 8,
    idleAlphaLight: 0.16,
    idleAlphaDark: 0.15,
    speedNear: 1100,
    speedFar: 80,
    speedFalloff: 240,
    damping: 1,
    borderCells: 6,
    turbulence: 0.45,
    turbulenceScale: 180,
    sourceFrequency: 6,
    sourceRadius: 36,
    sourceAmplitude: 1.4,
    waveGain: 3.5,
    glowDecay: 1.2,
    glowAlpha: 0.3,
    waveAlpha: 0.85,
    patchScale: 60,
    patchFloor: 0.3,
  };

  const PI2 = Math.PI * 2;
  const CARD_SELECTOR = [
    '.device-col .unit',
    '.device-col .slot-card',
    '.device-col .slot-bar',
    '.device-col .peer-pair',
    '.device-col .ext-monitor',
    '.device-col .ext-owner-entry',
    '.mobile-section .unit',
    '.mobile-section .slot-mini',
    '.mobile-section .ext-monitor',
    '.mobile-section .ext-owner-entry',
  ].join(', ');

  function parseCssColorToRgb(cssColor) {
    const s = String(cssColor || '').trim();
    if (!s) return null;
    if (s[0] === '#') {
      const hex = s.slice(1);
      if (hex.length === 3) {
        return [parseInt(hex[0] + hex[0], 16), parseInt(hex[1] + hex[1], 16), parseInt(hex[2] + hex[2], 16)];
      }
      if (hex.length >= 6) {
        return [parseInt(hex.slice(0, 2), 16), parseInt(hex.slice(2, 4), 16), parseInt(hex.slice(4, 6), 16)];
      }
    }
    const m = /rgba?\(\s*([\d.]+)[,\s]+([\d.]+)[,\s]+([\d.]+)/i.exec(s);
    if (m) return [Math.round(Number(m[1])), Math.round(Number(m[2])), Math.round(Number(m[3]))];
    return null;
  }

  function mixRgb(a, b, ratio) {
    return [
      Math.round(a[0] + (b[0] - a[0]) * ratio),
      Math.round(a[1] + (b[1] - a[1]) * ratio),
      Math.round(a[2] + (b[2] - a[2]) * ratio),
    ];
  }

  function buildPaletteLuts(tone, accentRgb, kind) {
    const isLight = tone === 'light';
    const isStage = kind === 'stage';
    const baseNeutral = isLight ? [116, 82, 126] : tone === 'geek' ? [124, 194, 232] : [196, 178, 230];
    const baseRgb = mixRgb(baseNeutral, accentRgb, isStage ? (isLight ? 0.52 : 0.44) : (isLight ? 0.36 : 0.34));
    const waveCore = isLight ? mixRgb(accentRgb, [84, 18, 88], 0.36) : mixRgb(accentRgb, [255, 255, 255], 0.16);
    const wavePeak = isLight ? mixRgb(accentRgb, [36, 14, 52], 0.25) : mixRgb(accentRgb, [255, 255, 255], 0.48);

    const ambSteps = 16;
    const minA = isStage ? (isLight ? 0.11 : 0.10) : kind === 'strip' ? (isLight ? 0.08 : 0.07) : (isLight ? 0.07 : 0.06);
    const maxA = isStage ? (isLight ? 0.42 : 0.39) : kind === 'strip' ? (isLight ? 0.28 : 0.26) : (isLight ? 0.25 : 0.23);
    const ambient = new Array(ambSteps);
    for (let i = 0; i < ambSteps; i++) {
      const u = i / (ambSteps - 1);
      const a = minA + (maxA - minA) * u;
      ambient[i] = `rgba(${baseRgb[0]},${baseRgb[1]},${baseRgb[2]},${a.toFixed(3)})`;
    }

    const crestSteps = 20;
    const crest = new Array(crestSteps);
    const peakAlpha = isLight ? 0.84 : 0.80;
    for (let i = 0; i < crestSteps; i++) {
      const u = i / (crestSteps - 1);
      const rgb = u < 0.65 ? mixRgb(baseRgb, waveCore, u / 0.65) : mixRgb(waveCore, wavePeak, (u - 0.65) / 0.35);
      const a = Math.min(peakAlpha, maxA + (peakAlpha - maxA) * Math.pow(u, 0.78));
      crest[i] = `rgba(${rgb[0]},${rgb[1]},${rgb[2]},${a.toFixed(3)})`;
    }

    const haloSteps = 8;
    const halo = new Array(haloSteps);
    for (let i = 0; i < haloSteps; i++) {
      const u = (i + 1) / haloSteps;
      const a = (isLight ? 0.14 : 0.20) * u;
      halo[i] = `rgba(${waveCore[0]},${waveCore[1]},${waveCore[2]},${a.toFixed(3)})`;
    }

    return { ambient, crest, halo };
  }

  function cardKind(el) {
    if (el.classList.contains('unit')) return el.classList.contains('stage') ? 'stage' : 'strip';
    return 'slot';
  }

  function readCardColor(el, tone) {
    const cs = getComputedStyle(el);
    const unitRaw = cs.getPropertyValue('--unit').trim();
    if (unitRaw) {
      const parsed = parseCssColorToRgb(unitRaw);
      if (parsed) return parsed;
    }
    const accentRaw = cs.getPropertyValue('--accent').trim();
    const parsedAccent = parseCssColorToRgb(accentRaw);
    if (parsedAccent) return parsedAccent;
    return tone === 'geek' ? [92, 210, 255] : tone === 'light' ? [229, 88, 168] : [235, 122, 217];
  }

  function attachDotMatrixHost(root, initialTone) {
    if (!root) return { setTone() {}, dispose() {} };
    let tone = initialTone || 'dark';
    let disposed = false;
    let raf = 0;
    let nextPhase = 0;
    const reduced = window.matchMedia('(prefers-reduced-motion: reduce)');
    const entries = new Map(); // el -> entry

    function wake() {
      if (disposed || document.hidden || raf) return;
      raf = requestAnimationFrame(tick);
    }

    function stop() {
      if (raf) {
        cancelAnimationFrame(raf);
        raf = 0;
      }
    }

    function createEntry(el) {
      const host = el.classList.contains('unit')
        ? (el.querySelector(':scope > .unit-surface') || el)
        : el;
      if (!host) return null;
      const canvas = document.createElement('canvas');
      canvas.className = 'activity-field dot-matrix-field';
      canvas.setAttribute('aria-hidden', 'true');
      host.prepend(canvas);
      const ctx = canvas.getContext('2d');
      if (!ctx) {
        canvas.remove();
        return null;
      }

      const phase = (nextPhase++ * 1.37) % PI2;
      const entry = {
        el,
        host,
        canvas,
        ctx,
        kind: cardKind(el),
        phase,
        w: 0,
        h: 0,
        dpr: 1,
        cols: 0,
        rows: 0,
        bx: new Float32Array(0),
        by: new Float32Array(0),
        mask: new Float32Array(0),
        count: 0,
        luts: null,
        waves: [],
        lastMove: 0,
        lastX: -100,
        lastY: -100,
        ro: null,
        onDown: null,
        onMove: null,
      };

      function refreshPalette() {
        entry.kind = cardKind(el);
        const rgb = readCardColor(el, tone);
        entry.luts = buildPaletteLuts(tone, rgb, entry.kind);
      }

      function layout() {
        if (disposed) return;
        const w = host.clientWidth;
        const h = host.clientHeight;
        const dpr = Math.min(window.devicePixelRatio || 1, 2);
        const nextKind = cardKind(el);
        const kindChanged = nextKind !== entry.kind;
        if (!kindChanged && w === entry.w && h === entry.h && dpr === entry.dpr) return;
        entry.w = w;
        entry.h = h;
        entry.dpr = dpr;
        refreshPalette();
        if (w <= 2 || h <= 2) {
          entry.count = 0;
          return;
        }
        canvas.width = Math.round(w * dpr);
        canvas.height = Math.round(h * dpr);
        ctx.setTransform(dpr, 0, 0, dpr, 0, 0);

        const step = entry.kind === 'stage' ? 9.0 : 8.5;
        const padX = (w % step) * 0.5 + step * 0.5;
        const padY = (h % step) * 0.5 + step * 0.5;
        const cols = Math.max(1, Math.floor((w - padX) / step) + 1);
        const rows = Math.max(1, Math.floor((h - padY) / step) + 1);
        const total = cols * rows;
        const bx = new Float32Array(total);
        const by = new Float32Array(total);
        const mask = new Float32Array(total);
        let idx = 0;
        const isStage = entry.kind === 'stage';
        for (let r = 0; r < rows; r++) {
          const y = padY + r * step;
          const edgeY = Math.min(1, (Math.min(y, h - y) + 2) / 14);
          for (let c = 0; c < cols; c++) {
            const x = padX + c * step;
            const nx = x / w;
            const edgeX = Math.min(1, (Math.min(x, w - x) + 2) / 18);
            // Soft readability taper behind left title block; full vibrant lattice across mid-to-right stage.
            const textMask = isStage
              ? (nx < 0.22 ? 0.52 + (nx / 0.22) * 0.48 : nx > 0.94 ? Math.max(0.45, 1 - (nx - 0.94) * 6) : 1)
              : (nx < 0.14 ? 0.62 + (nx / 0.14) * 0.38 : 1);
            bx[idx] = x;
            by[idx] = y;
            mask[idx] = edgeX * edgeY * textMask;
            idx++;
          }
        }
        entry.cols = cols;
        entry.rows = rows;
        entry.bx = bx;
        entry.by = by;
        entry.mask = mask;
        entry.count = total;
      }

      function addWave(x, y, click) {
        if (reduced.matches) return;
        const now = performance.now();
        entry.waves.push({
          x,
          y,
          t: now,
          click,
          power: click ? 1.65 : 0.36,
          life: click ? 2250 : 760,
          lifeSec: click ? 2.25 : 0.76,
        });
        if (entry.waves.length > 6) entry.waves.shift();
        wake();
      }

      entry.onDown = (event) => {
        if (event.button !== 0 && event.pointerType !== 'touch') return;
        const rect = host.getBoundingClientRect();
        if (!rect.width || !rect.height) return;
        addWave(event.clientX - rect.left, event.clientY - rect.top, true);
      };

      entry.onMove = (event) => {
        if (event.pointerType === 'touch' || reduced.matches) return;
        const now = performance.now();
        if (now - entry.lastMove < 95) return;
        const rect = host.getBoundingClientRect();
        if (!rect.width || !rect.height) return;
        const x = event.clientX - rect.left;
        const y = event.clientY - rect.top;
        if (Math.hypot(x - entry.lastX, y - entry.lastY) < 22) return;
        entry.lastMove = now;
        entry.lastX = x;
        entry.lastY = y;
        addWave(x, y, false);
      };

      entry.refreshPalette = refreshPalette;
      entry.layout = layout;
      entry.ro = new ResizeObserver(layout);
      entry.ro.observe(host);
      el.addEventListener('pointerdown', entry.onDown, { passive: true });
      el.addEventListener('pointermove', entry.onMove, { passive: true });
      layout();
      return entry;
    }

    function destroyEntry(el, entry) {
      entry.ro?.disconnect();
      el.removeEventListener('pointerdown', entry.onDown);
      el.removeEventListener('pointermove', entry.onMove);
      entry.canvas.remove();
    }

    function syncCards() {
      if (disposed) return;
      const found = new Set(root.querySelectorAll(CARD_SELECTOR));
      for (const [el, entry] of entries) {
        if (!found.has(el) || !el.isConnected) {
          destroyEntry(el, entry);
          entries.delete(el);
        } else {
          // If class flipped between .strip and .stage (e.g. ext-models passive probe), refresh immediately.
          const nextKind = cardKind(el);
          if (nextKind !== entry.kind) entry.layout();
        }
      }
      for (const el of found) {
        if (!entries.has(el)) {
          const entry = createEntry(el);
          if (entry) entries.set(el, entry);
        }
      }
      if (entries.size > 0) {
        if (reduced.matches) drawAll(performance.now(), true);
        else wake();
      }
    }

    function drawEntry(entry, now, still) {
      const { ctx, w, h, count, bx, by, mask, luts, waves, phase, kind } = entry;
      if (!count || !luts) return;

      // Expire finished ripples.
      let wLen = waves.length;
      if (wLen > 0) {
        let keep = 0;
        for (let i = 0; i < wLen; i++) {
          if (now - waves[i].t < waves[i].life) waves[keep++] = waves[i];
        }
        waves.length = keep;
        wLen = keep;
      }

      ctx.clearRect(0, 0, w, h);

      const t = still ? 0 : now * 0.001;
      const isStage = kind === 'stage';
      const baseMinR = isStage ? 0.95 : kind === 'strip' ? 0.85 : 0.80;
      const baseSpanR = isStage ? 0.82 : kind === 'strip' ? 0.60 : 0.56;
      const driftX = still ? 0 : (isStage ? 1.45 : 1.10);
      const driftY = still ? 0 : (isStage ? 1.75 : 1.25);

      const { ambient, crest, halo } = luts;
      const ambMax = ambient.length - 1;
      const crestMax = crest.length - 1;
      const haloMax = halo.length - 1;

      // Precompute active wave parameters once per card per frame.
      let wX, wY, wFront, wInv2, wTrailOffset, wFade, wClick;
      if (wLen > 0) {
        wX = new Float32Array(wLen);
        wY = new Float32Array(wLen);
        wFront = new Float32Array(wLen);
        wInv2 = new Float32Array(wLen);
        wTrailOffset = new Float32Array(wLen);
        wFade = new Float32Array(wLen);
        wClick = new Uint8Array(wLen);
        for (let j = 0; j < wLen; j++) {
          const wv = waves[j];
          const age = (now - wv.t) * 0.001;
          const progress = age / wv.lifeSec;
          wX[j] = wv.x;
          wY[j] = wv.y;
          // Smooth outward pond-ripple expansion sweeping all the way across the horizontal bar over 2.25s.
          wFront[j] = wv.click ? (268 * age - 14 * age * age) : (165 * age);
          const band = wv.click ? (15 + age * 14) : (13 + age * 9);
          wInv2[j] = 1 / (2 * band * band);
          wTrailOffset[j] = band * 2.15;
          wFade[j] = Math.pow(Math.max(0, 1 - progress), 1.15) * Math.exp(-age * 0.34) * wv.power;
          wClick[j] = wv.click ? 1 : 0;
        }
      }

      for (let i = 0; i < count; i++) {
        const m = mask[i];
        if (m <= 0.02) continue;
        const x0 = bx[i];
        const y0 = by[i];

        // Continuous organic flowing current across the card.
        const wA = Math.sin(x0 * 0.026 - t * 1.48 + y0 * 0.015 + phase);
        const wB = Math.sin(x0 * 0.015 + y0 * 0.038 - t * 0.94 + phase * 1.7);
        const wC = Math.cos((x0 - y0 * 0.6) * 0.012 - t * 0.56 + phase * 0.5);
        const flow = 0.48 * wA + 0.34 * wB + 0.18 * wC;
        const flowNorm = flow * 0.5 + 0.5;

        let px = x0 + wB * driftX;
        let py = y0 + wA * driftY;
        let energy = 0;

        if (wLen > 0) {
          let pushX = 0;
          let pushY = 0;
          for (let j = 0; j < wLen; j++) {
            const dx = x0 - wX[j];
            const dy = y0 - wY[j];
            const distSq = dx * dx + dy * dy;
            const front = wFront[j];
            // Quick radial bounding check to skip distant dots.
            const maxReach = front + 110;
            if (distSq > maxReach * maxReach) continue;
            const dist = Math.sqrt(distSq);
            const delta = dist - front;
            const inv2 = wInv2[j];
            const mainBand = Math.exp(-(delta * delta) * inv2);
            const tDelta = delta + wTrailOffset[j];
            const trailBand = wClick[j] ? Math.exp(-(tDelta * tDelta) * inv2 * 1.45) * 0.52 : 0;
            const envelope = mainBand + trailBand;
            if (envelope < 0.015) continue;

            const fade = wFade[j];
            const osc = Math.cos(delta * 0.11);
            const localEnergy = envelope * fade * (0.76 + 0.34 * Math.max(0, osc));
            energy += localEnergy;

            if (dist > 0.5) {
              // Crisp physical outward shove along the wave front, pulling back gently in the trough behind it.
              const radialMag = (mainBand * (0.92 + 0.36 * osc) - 0.24 * trailBand) * fade * (wClick[j] ? 7.2 : 2.5);
              const invDist = 1 / dist;
              pushX += dx * invDist * radialMag;
              pushY += dy * invDist * radialMag;
            }
          }
          // Smooth tanh clamp so overlapping clicks stay organic and never explode off-grid.
          px += 8.5 * Math.tanh(pushX / 8.5);
          py += 8.5 * Math.tanh(pushY / 8.5);
        }

        const clampedEnergy = Math.tanh(energy * 0.88);
        const radius = baseMinR + baseSpanR * flowNorm + clampedEnergy * 1.45;

        if (clampedEnergy > 0.05) {
          // Soft luminous bloom ONLY on active ripple crest dots (zero shadowBlur overhead).
          if (clampedEnergy > 0.28) {
            const hIdx = Math.min(haloMax, Math.floor(((clampedEnergy - 0.28) / 0.72) * haloMax));
            ctx.fillStyle = halo[hIdx];
            ctx.beginPath();
            ctx.arc(px, py, radius * 1.95, 0, PI2);
            ctx.fill();
          }
          const cIdx = Math.min(crestMax, Math.floor(clampedEnergy * crestMax));
          ctx.fillStyle = crest[cIdx];
        } else {
          const aIdx = Math.min(ambMax, Math.max(0, Math.floor(flowNorm * m * ambMax)));
          ctx.fillStyle = ambient[aIdx];
        }

        ctx.beginPath();
        ctx.arc(px, py, radius, 0, PI2);
        ctx.fill();
      }
    }

    function drawAll(now, still) {
      for (const entry of entries.values()) {
        drawEntry(entry, now, still);
      }
    }

    function tick(now) {
      raf = 0;
      if (disposed || document.hidden) return;
      const still = reduced.matches;
      drawAll(now, still);
      if (!still && entries.size > 0) {
        raf = requestAnimationFrame(tick);
      }
    }

    let syncTimer = 0;
    function scheduleSync() {
      if (disposed || syncTimer) return;
      syncTimer = requestAnimationFrame(() => {
        syncTimer = 0;
        syncCards();
      });
    }

    const mo = new MutationObserver((mutations) => {
      for (const m of mutations) {
        if (m.type === 'childList') {
          const nodes = [...m.addedNodes, ...m.removedNodes];
          if (nodes.every(n => n instanceof HTMLElement && n.classList.contains('dot-matrix-field'))) continue;
        }
        scheduleSync();
        return;
      }
    });
    mo.observe(root, { childList: true, subtree: true, attributes: true, attributeFilter: ['class'] });

    const onVisibility = () => {
      if (document.hidden) stop();
      else if (entries.size > 0 && !reduced.matches) wake();
    };
    const onMotion = () => {
      stop();
      if (entries.size > 0) {
        if (reduced.matches) drawAll(performance.now(), true);
        else wake();
      }
    };

    document.addEventListener('visibilitychange', onVisibility);
    reduced.addEventListener('change', onMotion);
    syncCards();

    return {
      setTone(nextTone) {
        tone = nextTone || 'dark';
        for (const entry of entries.values()) entry.refreshPalette();
        if (reduced.matches) drawAll(performance.now(), true);
      },
      dispose() {
        disposed = true;
        if (syncTimer) { cancelAnimationFrame(syncTimer); syncTimer = 0; }
        stop();
        mo.disconnect();
        document.removeEventListener('visibilitychange', onVisibility);
        reduced.removeEventListener('change', onMotion);
        for (const [el, entry] of entries) destroyEntry(el, entry);
        entries.clear();
      },
    };
  }

  return {
    RIPPLE,
    parseCssColorToRgb,
    attachDotMatrixHost,
  };
})();

export default rippleCore;

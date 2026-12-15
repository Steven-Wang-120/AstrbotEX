// An orthographic, palette-shaded moon. Only the longitude changes between frames.
(() => {
  const moon = document.getElementById("moon");
  const ctx = moon.getContext("2d", { alpha: true });
  const size = moon.width;
  const radius = size / 2;
  const width = 768, height = width / 2;
  const terrain = new Float32Array(width * height);
  const tau = 2 * Math.PI;
  let seed = 9135;
  function random() {
    seed = (Math.imul(seed, 1664525) + 1013904223) >>> 0;
    return seed / 4294967296;
  }

  // Seamless lunar plains at several scales, with sharply stepped edges.
  for (const [period, strength] of [[64, 3.9], [24, 2.1], [8, 1.3], [3, .8]]) {
    const cols = width / period;
    const grid = Float32Array.from({ length: cols * (height / period + 1) }, () => random() - .5);
    for (let y = 0; y < height; y++) {
      const row = Math.floor(y / period) * cols, v = y % period / period;
      for (let x = 0; x < width; x++) {
        const a = row + Math.floor(x / period), b = row + (Math.floor(x / period) + 1) % cols;
        const u = x % period / period;
        terrain[y * width + x] += strength * (
          (grid[a] * (1 - u) + grid[b] * u) * (1 - v) +
          (grid[a + cols] * (1 - u) + grid[b + cols] * u) * v
        );
      }
    }
  }
  for (let i = 0; i < terrain.length; i++) {
    const n = terrain[i];
    terrain[i] = (n < -.7 ? -1.85 : n < -.36 ? -.9 : n > .95 ? .55 : 0) + n * .24 + random() * .6;
  }

  function crater(x, y, r) {
    const aspect = Math.max(.24, Math.sin(y / height * Math.PI));
    const w = Math.ceil(1.3 * r / aspect);
    for (let j = -Math.ceil(r * 1.3); j <= r * 1.3; j++) {
      for (let i = -w; i <= w; i++) {
        const d = Math.hypot(i * aspect, j) / r + (random() - .5) * .08;
        if (d > 1.22) continue;
        const k = (y + j) * width + (x + i + width) % width;
        const light = (.58 * i * aspect - .82 * j) / r;
        if (d > 1) terrain[k] += .7 + light * 1.6;
        else if (d > .7) terrain[k] += -.95 - light * 2.4;
        else terrain[k] = terrain[k] * .62 - 1.05 - light * .5;
      }
    }
  }
  for (let i = 0; i < 560; i++) {
    crater(Math.floor(random() * width), 34 + Math.floor(random() * (height - 68)), 1.4 + random() ** 5 * 10);
  }
  for (const c of [[369, 128, 21], [417, 94, 12], [443, 158, 16], [402, 183, 8],
                   [332, 158, 10], [454, 121, 5], [379, 79, 7], [469, 205, 21]]) crater(...c);

  const palette = ["#387965", "#448f74", "#54a383", "#68b493", "#80c4a2", "#94d2af",
    "#a8dfbd", "#b9e9c9", "#ccf1d4", "#dcf7df", "#eafce8", "#f5fff1"];
  const colors = palette.map(hex => parseInt(hex.slice(1), 16));
  const frame = ctx.createImageData(size, size);
  const longitude = new Float32Array(size * size);
  const latitude = new Int32Array(size * size);
  const light = new Float32Array(size * size);
  const pixels = [];
  for (let y = 0; y < size; y++) {
    for (let x = 0; x < size; x++) {
      const u = (x + .5 - radius) / radius, v = (y + .5 - radius) / radius;
      const z2 = 1 - u * u - v * v;
      if (z2 < 0) continue;
      const z = Math.sqrt(z2), k = y * size + x;
      pixels.push(k);
      longitude[k] = width * (.5 + Math.atan2(u, z) / tau);
      latitude[k] = Math.floor(height * (.5 + Math.asin(v) / Math.PI)) * width;
      const sun = .45 * u - .65 * v + .60 * z;
      const dither = ((x + y) % 2 - .5) * .45;
      light[k] = 3.5 + 5.4 * sun + dither + (z < .17 ? 2 : 0);
    }
  }
  function render(angle) {
    for (const k of pixels) {
      const index = latitude[k] + Math.floor(longitude[k] + angle) % width;
      const tone = Math.max(0, Math.min(colors.length - 1, Math.floor(light[k] + terrain[index])));
      const color = colors[tone];
      frame.data[4 * k] = color >> 16;
      frame.data[4 * k + 1] = (color >> 8) & 255;
      frame.data[4 * k + 2] = color & 255;
      frame.data[4 * k + 3] = 255;
    }
    ctx.putImageData(frame, 0, 0);
  }

  const sky = document.getElementById("stars");
  function stars() {
    seed = 725;
    const w = sky.width = Math.ceil(innerWidth / 2), h = sky.height = Math.ceil(innerHeight / 2);
    const pen = sky.getContext("2d");
    for (let i = 0; i < w * h / 1450; i++) {
      const x = Math.floor(random() * w), y = Math.floor(random() * h);
      pen.fillStyle = random() > .53 ? "#ffffffdd" : "#66b69866";
      const side = random() > .88 ? 2 : 1;
      pen.fillRect(x, y, side, side);
    }
    const sparkle = ["...#...", "...#...", "..###..", "#######", "..###..", "...#...", "...#..."];
    for (const [u, v, scale, white] of [[.09,.35,1], [.153,.226,2,1], [.314,.136,1],
      [.477,.278,2], [.543,.405,1,1], [.59,.1,1], [.94,.21,1], [.923,.81,2,1], [.51,.86,1]]) {
      pen.fillStyle = white ? "#fff" : "#64af92";
      sparkle.forEach((line, y) => Array.from(line).forEach((c, x) => {
        if (c === "#") pen.fillRect(Math.round(w * u) + x * scale, Math.round(h * v) + y * scale, scale, scale);
      }));
    }
    for (const [u, v, n] of [[.39, .21, 19], [.075, .48, 12], [.495, .52, 11], [.88, .14, 10]]) {
      for (let i = 0; i < n; i++) {
        pen.fillStyle = "rgba(95,176,144," + (.58 * (1 - i / n)) + ")";
        pen.fillRect(Math.floor(w * u) + i * 2, Math.floor(h * v) - i, 2, i < 3 ? 2 : 1);
      }
    }
  }
  window.addEventListener("resize", stars);
  stars();
  const reduced = matchMedia("(prefers-reduced-motion: reduce)");
  let timer, angle = 0;
  function update() {
    clearInterval(timer);
    if (!reduced.matches && !document.hidden) {
      timer = setInterval(() => {
        angle = (angle + .55) % width;
        render(angle);
      }, 120);
    }
  }
  render(0);
  reduced.addEventListener("change", update);
  document.addEventListener("visibilitychange", update);
  update();
})();

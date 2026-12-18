// Bus passenger counter UI: counts, tracks view and line settings.

const $ = id => document.getElementById(id);
const ui = new WebUI();
let state = null;
let dragging = false;

// ---- video stream of the detection Brick (port 4912) ----
const video = $('video');
const streamUrl = `http://${window.location.hostname}:4912/embed`;
const retry = setInterval(() => { video.src = streamUrl; }, 2000);
video.onload = () => {
  clearInterval(retry);
  $('videoWait').hidden = true;
  video.hidden = false;
};

// ---- socket ----
ui.on_connect(() => { $('conn').textContent = '接続中'; $('conn').className = 'badge on'; });
ui.on_disconnect(() => { $('conn').textContent = '未接続'; $('conn').className = 'badge off'; });
ui.on_message('state', s => {
  state = s;
  $('boarded').textContent = s.boarded;
  $('alighted').textContent = s.alighted;
  $('onboard').textContent = s.onboard;
  $('fps').textContent = s.fps.toFixed(1);
  if (!dragging) syncSettings(s.settings);
  draw();
});

// ---- settings ----
function syncSettings(st) {
  document.querySelectorAll('input[name="orient"]').forEach(r => { r.checked = r.value === st.orientation; });
  $('pos').value = st.position;
  $('posVal').textContent = Number(st.position).toFixed(2);
  $('invert').checked = st.invert;
  const horiz = st.orientation === 'horizontal';
  const dir = horiz ? (st.invert ? '上向き' : '下向き') : (st.invert ? '左向き' : '右向き');
  $('dirText').textContent = `現在：画面で${dir}に横切ると「乗車」`;
}
function sendSettings() {
  const orient = document.querySelector('input[name="orient"]:checked');
  ui.send_message('set_line', {
    orientation: orient ? orient.value : 'horizontal',
    position: parseFloat($('pos').value),
    invert: $('invert').checked,
  });
}
document.querySelectorAll('input[name="orient"]').forEach(r => r.addEventListener('change', sendSettings));
$('invert').addEventListener('change', sendSettings);
$('pos').addEventListener('input', () => { dragging = true; $('posVal').textContent = Number($('pos').value).toFixed(2); });
$('pos').addEventListener('change', () => { dragging = false; sendSettings(); });

// reset with an in-page confirmation (two clicks within 3 s)
let armTimer = null;
$('reset').addEventListener('click', () => {
  const b = $('reset');
  if (b.classList.contains('armed')) {
    clearTimeout(armTimer);
    b.classList.remove('armed');
    b.textContent = 'カウントをリセット';
    $('resetHint').textContent = '';
    ui.send_message('reset', {});
    return;
  }
  b.classList.add('armed');
  b.textContent = 'もう一度押すとリセット';
  $('resetHint').textContent = '3秒以内に確定してください';
  armTimer = setTimeout(() => {
    b.classList.remove('armed');
    b.textContent = 'カウントをリセット';
    $('resetHint').textContent = '';
  }, 3000);
});

// ---- tracks canvas ----
const cv = $('tracks');
const ctx = cv.getContext('2d');
const css = name => getComputedStyle(document.documentElement).getPropertyValue(name).trim();

function draw() {
  if (!state) return;
  const W = cv.width, H = cv.height;
  ctx.clearRect(0, 0, W, H);
  const [[x1, y1], [x2, y2]] = state.line;
  const horiz = Math.abs(y2 - y1) < Math.abs(x2 - x1);

  // hysteresis band
  ctx.fillStyle = css('--accent') + '22';
  if (horiz) ctx.fillRect(0, (y1 - state.margin) * H, W, 2 * state.margin * H);
  else ctx.fillRect((x1 - state.margin) * W, 0, 2 * state.margin * W, H);

  // line
  ctx.strokeStyle = css('--accent');
  ctx.lineWidth = 3;
  ctx.setLineDash([10, 6]);
  ctx.beginPath(); ctx.moveTo(x1 * W, y1 * H); ctx.lineTo(x2 * W, y2 * H); ctx.stroke();
  ctx.setLineDash([]);

  // boarding arrow (towards the in_side of the line)
  const inv = state.settings.invert;
  const cx = horiz ? W * 0.08 : x1 * W, cy = horiz ? y1 * H : H * 0.1;
  const dx = horiz ? 0 : (inv ? -1 : 1), dy = horiz ? (inv ? -1 : 1) : 0;
  arrow(cx - dx * 30, cy - dy * 30, cx + dx * 30, cy + dy * 30, css('--accent'));
  ctx.fillStyle = css('--accent');
  ctx.font = '14px system-ui, sans-serif';
  ctx.fillText('乗車', cx + (horiz ? 10 : dx * 36), cy + (horiz ? dy * 30 : -10));

  // tracks
  for (const t of state.tracks) {
    const [bx1, by1, bx2, by2] = t.box;
    const col = t.confirmed ? css('--in') : css('--muted');
    ctx.strokeStyle = col;
    ctx.lineWidth = 2;
    ctx.strokeRect(bx1 * W, by1 * H, (bx2 - bx1) * W, (by2 - by1) * H);
    ctx.beginPath();
    ctx.arc(((bx1 + bx2) / 2) * W, ((by1 + by2) / 2) * H, 4, 0, Math.PI * 2);
    ctx.fillStyle = col;
    ctx.fill();
    ctx.font = 'bold 14px system-ui, sans-serif';
    ctx.fillText(`#${t.id} ${t.score.toFixed(2)}`, bx1 * W + 4, Math.max(by1 * H - 6, 14));
  }
}

function arrow(ax, ay, bx, by, color) {
  ctx.strokeStyle = color;
  ctx.fillStyle = color;
  ctx.lineWidth = 3;
  ctx.beginPath(); ctx.moveTo(ax, ay); ctx.lineTo(bx, by); ctx.stroke();
  const a = Math.atan2(by - ay, bx - ax);
  ctx.beginPath();
  ctx.moveTo(bx, by);
  ctx.lineTo(bx - 10 * Math.cos(a - 0.5), by - 10 * Math.sin(a - 0.5));
  ctx.lineTo(bx - 10 * Math.cos(a + 0.5), by - 10 * Math.sin(a + 0.5));
  ctx.closePath();
  ctx.fill();
}

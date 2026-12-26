const main = document.getElementById('main');
const toast = document.getElementById('toast');

/** 並べる中身から、出さないもの(null など)を除く。除かないと、null という文字が画面に出る。 */
const shown = children => children.flat().filter(c => c !== null && c !== undefined && c !== false);

let enterSends = true; // 画面全体の設定。false なら、Enter で改行、Ctrl+Enter で送信

/** 会話の入力欄のキー操作。日本語の変換を決める Enter では送らず、Shift+Enter はいつも改行にする。 */
const enterToSend = send => event => {
  if (event.key !== 'Enter' || event.isComposing || event.shiftKey) return;
  event.preventDefault();
  if ((event.ctrlKey || event.metaKey) === enterSends) document.execCommand('insertText', false, '\n'); // 元に戻す操作が効くように、直接は書き換えない
  else if (!event.repeat) send();
};

/** 要素を作る。文字は必ずテキストとして入れるので、物語の内容が HTML として動くことはない。 */
function h(tag, props = {}, ...children) {
  const [name, ...classes] = tag.split('.');
  const el = document.createElement(name);
  if (classes.length) el.className = classes.join(' ');
  for (const [key, value] of Object.entries(props)) {
    if (key.startsWith('on')) el.addEventListener(key.slice(2), value);
    else if (key in el) el[key] = value;
    else el.setAttribute(key, value);
  }
  el.append(...shown(children));
  return el;
}

let toastTimer;
function say(message) {
  toast.textContent = message;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => { toast.textContent = ''; }, 6000);
}

async function api(method, path, body) {
  let response;
  try {
    response = await fetch('/api' + path, {
      method, ...(method === 'POST' || method === 'PUT'
        ? { headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body ?? {}) } : {}),
    });
  } catch {
    throw new Error('サーバーに接続できません。起動しているか確認してください。');
  }
  if (response.status === 401) location.reload(); // PC で許可が取り消された。許可を求める画面に変わる
  const data = await response.json().catch(() => ({}));
  if (!response.ok) throw new Error(data.error ?? '処理できませんでした。');
  return data;
}

/** 押している間は二度押しを防ぎ、失敗したら理由を出す。 */
function action(work) {
  return async event => {
    event.preventDefault();
    const button = event.submitter ?? event.currentTarget;
    button.disabled = true;
    try { await work(event); } catch (error) { say(error.message); } finally { button.disabled = false; }
  };
}

const button = (label, work, kind = '') => h('button' + kind, { type: 'button', onclick: action(work) }, label);
const date = seconds => new Date(seconds * 1000).toLocaleString('ja-JP', { dateStyle: 'medium', timeStyle: 'short' });
const lines = text => text.split('\n').map(t => t.trim()).filter(Boolean);

function field(label, name, value, { note, rows, ...props } = {}) {
  return h('label', {}, label, note && h('span.soft', {}, note),
    h(rows ? 'textarea' : 'input', { name, value: value ?? '', ...(rows ? { rows } : {}), ...props }));
}

function choose(name, value, options, props = {}) {
  return h('select', { name, ...props }, options.map(([v, label]) => h('option', { value: v, selected: v === value }, label)));
}

// 画面全体の設定

const keyNote = h('span'); // 会話の画面に置く、キー操作の説明

function useSettings(settings) {
  enterSends = settings.enter_sends;
  keyNote.textContent = enterSends ? 'Enter で送信、Ctrl+Enter で改行。' : 'Ctrl+Enter で送信、Enter で改行。';
}

// 本文の大きさ。画面の大きさは機器ごとに違うので、サーバーではなくブラウザに残す
const READ = { key: 'read-size', normal: 17, min: 13, max: 28 };
let readSize = READ.normal;

function useReadSize(size) {
  readSize = Number.isInteger(size) && size >= READ.min && size <= READ.max ? size : READ.normal;
  document.documentElement.style.setProperty('--read', `${readSize}px`);
}
useReadSize(Number(localStorage.getItem(READ.key)));

function readSettings() {
  const now = h('span.soft');
  const range = h('input', { type: 'range', min: READ.min, max: READ.max, step: 1, oninput: () => show(Number(range.value)) });
  function show(size) {
    useReadSize(size);
    localStorage.setItem(READ.key, readSize);
    range.value = readSize;
    now.textContent = readSize === READ.normal ? `${readSize}(標準)` : readSize;
  }
  show(readSize);
  return h('div', {}, h('label', {}, '本文の大きさ', now, range),
    h('div.prose.sample', {}, h('p', {}, '窓の外では、まだ雪が降り続いている。')),
    h('div.row', {}, h('span.soft', {}, 'この機器だけに効きます。'), h('button.plain.push', { type: 'button', onclick: () => show(READ.normal) }, '標準に戻す')));
}

function openSettings() {
  const toggle = h('input', { type: 'checkbox', role: 'switch', checked: enterSends, onchange: async () => {
    toggle.disabled = true;
    try { useSettings(await api('PUT', '/settings', { enter_sends: toggle.checked })); } catch (error) { say(error.message); }
    toggle.checked = enterSends;
    toggle.disabled = false;
    toggle.focus();
  } });
  const box = h('dialog', { onclose: () => box.remove(), onclick: event => { if (event.target === box) box.close(); } },
    h('div.row', {}, h('h2', { style: 'margin:0' }, '設定'), h('button.push', { type: 'button', onclick: () => box.close() }, '閉じる')),
    h('label.switch', {}, toggle, h('span', {}, 'Enter で送信する')),
    h('p.soft', {}, 'オンなら Enter で送信、Ctrl+Enter で改行。オフなら逆になります。会話の入力欄と、返事を作り直す注文の欄で使います。'),
    readSettings(), place.here && phoneSettings());
  document.body.append(box);
  box.showModal();
}
document.getElementById('settings').addEventListener('click', openSettings);

// スマホから遊ぶ。許可と取り消しは、サーバーのある PC の画面からだけできる

let place = { here: false, address: '' };

/** 1と0の行を、余白の付いた白黒の図にする。暗い画面でも読み取れるように、色は固定する。 */
function qrPicture(rows) {
  const make = (name, props) => {
    const el = document.createElementNS('http://www.w3.org/2000/svg', name);
    for (const [key, value] of Object.entries(props)) el.setAttribute(key, value);
    return el;
  };
  const size = rows.length + 8;
  const dots = rows.flatMap((row, y) => [...row].map((v, x) => v === '1' ? `M${x + 4} ${y + 4}h1v1h-1z` : '')).join('');
  const svg = make('svg', { viewBox: `0 0 ${size} ${size}`, class: 'qr', role: 'img', 'aria-label': 'スマホで開くアドレスの QR コード', 'shape-rendering': 'crispEdges' });
  svg.append(make('rect', { width: size, height: size, fill: '#fff' }), make('path', { d: dots, fill: '#000' }));
  return svg;
}

function phoneSettings() {
  const box = h('section.phone', {}, h('h2', {}, 'スマホで遊ぶ'));
  if (!place.address) {
    box.append(h('p.soft', {}, 'アプリを終了し、python -m roleplay --lan で起動し直すと、同じ Wi-Fi のスマホから開けるようになります。'));
    return box;
  }
  const list = h('div');
  let drawn = '';
  const refresh = async () => {
    const { devices } = await api('GET', '/devices');
    if (JSON.stringify(devices) === drawn) return;
    drawn = JSON.stringify(devices);
    list.replaceChildren(...(devices.length ? devices.map(d => h('div.fact', {}, h('div.row', {},
      h('span', {}, d.name, h('span.soft', {}, ` ${date(d.added_at)} に許可 / 最後に使ったのは ${date(d.seen_at)}`)),
      button('取り消す', async () => {
        if (!confirm(`${d.name} の許可を取り消しますか?もう一度使うには、許可し直しが必要です。`)) return;
        await api('DELETE', `/devices/${d.id}`);
        await refresh();
      }, '.plain.danger.push')))) : [h('p.soft', {}, '許可した機器はありません。')]));
  };
  api('GET', '/devices').then(({ qr }) => {
    box.append(h('div.scan', {}, qrPicture(qr), h('div', {}, h('p', {}, 'スマホのカメラで読み取るか、次のアドレスを開きます。'), h('p', {}, h('b', {}, place.address)),
      h('p.soft', {}, '初めての機器は「許可を求める」を押すと、この画面に番号が出ます。通信は暗号化されないので、家の Wi-Fi だけで使ってください。'))),
      h('h3', {}, '許可した機器'), list);
    const timer = setInterval(() => box.isConnected ? refresh().catch(() => {}) : clearInterval(timer), 2000);
    return refresh();
  }).catch(error => box.append(h('p.bad', {}, error.message)));
  return box;
}

/** 許可を求めている機器を、画面の上に出す。 */
const knock = document.getElementById('knock');
let knocking = '';
async function watchKnocks() {
  // 開いている窓の後ろに隠れると押せないので、窓の中に出す
  const front = [...document.querySelectorAll('dialog[open]')].at(-1);
  if (front && knock.parentElement !== front) front.prepend(knock);
  if (!front && knock.nextElementSibling !== main) main.before(knock);
  try {
    const { waiting } = await api('GET', '/devices');
    if (JSON.stringify(waiting) !== knocking) { // 変わったときだけ作り直し、押しかけたボタンを消さない
      knocking = JSON.stringify(waiting);
      const answer = (w, allow) => button(allow ? '許可する' : '断る', async () => {
        await api('PUT', '/devices/waiting', { code: w.code, allow });
        say(allow ? `${w.name} を許可しました。` : '断りました。');
        await watchKnocks();
      }, allow ? '.main' : '');
      knock.replaceChildren(...waiting.map(w => h('div.row', {},
        h('span', {}, `${w.name}(${w.ip})が接続を求めています。機器の画面の番号が `, h('b', {}, w.code), ' と同じなら、許可してください。'),
        answer(w, true), answer(w, false))));
    }
  } catch { /* サーバーが止まっている間は、次の機会に確かめる */ }
}

// LLM の選択

const llmNote = h('span'); // 会話の画面に置く、送り先の説明

function drawLLM(state) {
  const { kind, model, url, models, error } = state;
  const local = kind === 'lmstudio';
  const now = local && models.find(m => m.id === model);
  const listed = local && !now ? [{ id: model, name: model }, ...models] : models;
  const label = m => `${m.name}${m.context ? `(文脈 ${m.context.toLocaleString()})` : m.instance ? '(未読み込み)' : '(見つかりません)'}`;
  const select = h('select', { ariaLabel: '使う LLM', title: error || '返事、記憶、下書きに使う LLM', onchange: async () => {
    select.disabled = true;
    const next = select.value ? { kind: 'lmstudio', model: select.value } : { kind: 'claude', model: '' };
    try { await api('PUT', '/llm', next); drawLLM({ ...state, ...next }); } catch (failure) { say(failure.message); drawLLM(state); }
  } }, h('option', { value: '', selected: !local }, 'claude'),
    listed.length > 0 && h('optgroup', { label: 'LM Studio' }, listed.map(m => h('option', { value: m.id, selected: local && m.id === model }, label(m)))));
  document.getElementById('llm').replaceChildren(...shown([select, place.here && h('button', { type: 'button', onclick: () => connectDialog(state) }, '接続')]));
  llmNote.textContent = !local ? '設定、記憶、会話は claude に送られます。'
    : `設定、記憶、会話は LM Studio(${new URL(url).host})に送られます。`
      + (now?.context && now.context < 16000 ? '文脈の長さが短いので、古い会話が抜けやすくなります。' : '');
}

const loadLLM = () => api('GET', '/llm').then(drawLLM).catch(error => say(error.message));

function connectDialog(state) {
  const status = h('p.soft', { role: 'status' }, state.error);
  const box = h('dialog', { onclose: () => box.remove() }, h('form', { onsubmit: action(async event => {
    status.textContent = '接続を確かめています…';
    try {
      drawLLM(await api('PUT', '/llm/server', Object.fromEntries(new FormData(event.target))));
      box.close();
      say('接続しました。使うモデルを画面の上で選んでください。');
    } catch (error) { status.textContent = error.message; }
  }) },
    h('h2', {}, 'LM Studio への接続'),
    field('接続先', 'url', state.url, { required: true, placeholder: 'http://192.168.0.10:1234' }),
    field('API トークン', 'token', '', { type: 'password', autocomplete: 'off',
      note: state.has_token ? '保存済み。変えるときだけ入力' : 'LM Studio で認証を有効にしているときに必要' }),
    h('p.soft', { style: 'margin-top:10px' }, 'トークンは、この PC の data フォルダーに暗号化せずに保存します。'),
    status,
    h('div.row', { style: 'margin-top:18px' }, h('button.main', {}, '接続する'), h('button', { type: 'button', onclick: () => box.close() }, 'やめる'))));
  document.body.append(box);
  box.showModal();
}

// 絵

const picture = (id, kind, alt = '') => id ? h(`img.${kind}`, { src: `/images/${id}`, alt }) : null;

/** 絵を作る方法の選択。何がどこへ送られるかも出す。 */
async function painterChoice() {
  const { kind, options, file, error } = await api('GET', '/painter');
  if (!options.some(o => o.id === kind)) options.unshift({ id: kind, label: `${kind}(見つかりません)`, note: '設定ファイルを直すか、選び直してください。' });
  const note = h('p.soft');
  const tell = id => { note.textContent = options.find(o => o.id === id).note; };
  const select = choose('painter', kind, options.map(o => [o.id, o.label]), { onchange: action(async () => {
    await api('PUT', '/painter', { kind: select.value });
    tell(select.value);
  }) });
  tell(kind);
  return h('div', {}, h('label', {}, '絵を作る方法', select), note,
    file && h('p.soft', {}, `方法の追加や変更は ${file} で行います。`),
    error && h('p.bad', {}, `設定ファイルに誤りがあります。${error}`));
}

/** 1枚分の絵の欄。subject は人物の目印で、表紙なら空。read は今の設定、drafted は AI が考えた外見の受け取り。 */
function pictureBox(storyId, subject, images, read, drafted) {
  const label = subject ? '人物の絵' : '表紙';
  const view = h('div.shots');
  const status = h('p.waiting', { hidden: true }, '絵を作っています。1〜2分かかることがあります…');
  const input = h('input', { name: 'order', maxLength: 1000, ariaLabel: `${label}への注文`, placeholder: '注文(空欄でもよい)。例: もっと年上に' });
  const make = button('', async () => {
    const order = input.value.trim();
    status.hidden = false;
    try {
      const answer = await api('POST', `/stories/${storyId}/images`, { story: read(), subject, order, edit: true });
      if (answer.look) drafted?.(answer.look);
      draw(answer.images);
      input.value = '';
    } finally { status.hidden = true; }
  });
  input.addEventListener('keydown', e => {
    if (e.key !== 'Enter' || e.isComposing) return;
    e.preventDefault();
    make.click();
  });
  const file = h('input', { type: 'file', accept: 'image/png,image/jpeg,image/webp', hidden: true, onchange: async () => {
    const chosen = file.files[0];
    file.value = '';
    if (!chosen) return;
    try {
      if (chosen.size > 15_000_000) throw new Error('画像は 15 MB までです。');
      const response = await fetch(`/api/stories/${storyId}/images/upload?subject=${subject}`, { method: 'POST', headers: { 'Content-Type': chosen.type }, body: chosen });
      const answer = await response.json();
      if (!response.ok) throw new Error(answer.error);
      draw(answer.images);
    } catch (error) { say(error.message); }
  } });
  const reload = async () => draw((await api('GET', '/stories')).find(s => s.id === storyId).images);
  function draw(all) {
    const mine = all.filter(i => i.subject === subject);
    const now = mine.find(i => i.chosen);
    make.textContent = now ? '作り直す' : '絵を作る';
    view.replaceChildren(...[
      now && picture(now.id, subject ? 'portrait' : 'cover', label),
      mine.length > 1 && h('div.others', {}, mine.map(i => h('button.shot', {
        type: 'button', ariaPressed: String(!!i.chosen), title: i.note || '注文なし', ariaLabel: `${label}の候補${i.chosen ? '(使用中)' : ''}`,
        onclick: action(async () => { await api('PUT', `/images/${i.id}`); await reload(); }),
      }, picture(i.id, 'thumb')))),
      now && button('この絵を消す', async () => {
        if (!confirm('この絵を消しますか?元に戻せません。')) return;
        await api('DELETE', `/images/${now.id}`);
        await reload();
      }, '.plain.danger'),
    ].filter(Boolean));
  }
  draw(images);
  return h('div.pictures', {}, view, h('div.order', {}, h('div.row', {}, input, make, button('手持ちの画像', () => file.click())), status), file);
}

// 物語

const MODES = [['guide', 'ゆるく導く'], ['must', '要所は必ず起こす'], ['seed', 'きっかけだけ']];
const PACES = [['slow', 'じっくり'], ['normal', 'ふつう'], ['fast', '速い']];
const EXTRAS = [['none', '出さない'], ['allow', '必要なら出してよい']];
const KINDS = ['世界のルール', 'プレーヤーの行動制限', '描写の範囲', '語り方の決まり'];
let draft = null; // 下書きを編集画面へ渡す

async function storiesPage() {
  const stories = await api('GET', '/stories');
  const request = h('textarea', { rows: 3, name: 'request', required: true, maxLength: 4000, placeholder: '例: 雪の山小屋で起きる、静かなミステリー。登場人物は3人' });
  const status = h('p.waiting', { hidden: true }, '下書きを作っています。1分ほどかかることがあります…');
  return [
    h('div.head', {}, h('h1', {}, '物語'), h('a.button', { href: '#/stories/new' }, '空の状態から書く')),
    h('form.panel', { onsubmit: action(async () => {
      const here = location.hash;
      status.hidden = false;
      try {
        const story = await api('POST', '/stories/draft', { request: request.value });
        draft = story;
        if (location.hash === here) location.hash = '#/stories/new';
        else say('下書きができました。「空の状態から書く」で開けます。');
      } finally { status.hidden = true; }
    }) }, h('label', { style: 'margin-top:0' }, 'どんな物語にしますか', request),
      h('div.row', { style: 'margin-top:10px' }, h('button.main', {}, 'AI に下書きさせる'), status)),
    stories.length ? stories.map(s => h('article.panel', {},
      picture(s.images.find(i => i.chosen && !i.subject)?.id, 'cover'),
      h('h3', {}, s.title), h('p.clip', {}, s.world || s.opening),
      h('div.row', {},
        h('span.soft', {}, `${s.characters.map(c => c.name).join('、') || '登場人物なし'} / セッション ${s.sessions} 件`),
        h('a.button.push', { href: `#/stories/${s.id}` }, '編集'),
        button('複製', async () => { await api('POST', '/stories', { ...s, title: s.title + '(複製)' }); await render(); }),
        button('削除', async () => {
          if (!confirm(`「${s.title}」を削除しますか?元に戻せません。\n\n始めているセッション ${s.sessions} 件は残り、続きを遊べます。${s.images.length ? `付けた絵 ${s.images.length} 枚は消え、セッションでも出なくなります。` : ''}`)) return;
          await api('DELETE', `/stories/${s.id}`); await render();
        }, '.danger'))))
      : h('p.empty', {}, 'まだ物語がありません。上に要望を書くと、AI が設定の下書きを作ります。'),
  ];
}

const STORY_FIELDS = ['title', 'world', 'opening', 'player_role', 'narrator_voice', 'narrator_length', 'mode', 'pace', 'extras', 'art_style', 'world_arc'];
const PERSON_FIELDS = ['name', 'alias', 'look', 'personality', 'voice', 'length', 'sample', 'goal', 'relations', 'arc'];

async function storyPage(id) {
  let story = { characters: [], rules: [], plot: [], mode: 'guide' };
  if (id === 'new') { story = draft ?? story; }
  else {
    story = (await api('GET', '/stories')).find(s => s.id === Number(id));
    if (!story) throw new Error('この物語は見つかりません。');
  }
  story = { pace: 'normal', extras: 'none', ...story }; // 前の版で作った物語には、ない
  const sessions = story.sessions ?? 0;
  const painter = id === 'new' ? null : await painterChoice();
  // 注文で設定を並べ直しても、絵の欄は作り直さない。作っている途中の絵や、付けたばかりの絵が消えないようにする
  const boxes = new Map();
  const pictures = (subject, drafted) => {
    if (id === 'new') return h('p.soft', {}, '物語を保存すると、絵を付けられます。');
    const slot = boxes.get(subject) ?? { drafted: null };
    slot.drafted = drafted;
    slot.box ??= pictureBox(story.id, subject, story.images, () => read(), look => slot.drafted?.(look));
    boxes.set(subject, slot);
    return slot.box;
  };
  const history = []; // AI が直す前の内容。「元に戻す」で使う
  const holder = h('div');
  const result = h('div.panel.result', { role: 'status', hidden: true });

  /** 注文を送り、返ってきた案を画面に入れる。number は 1 から始まる人物の番号で、なければ物語全体。 */
  async function revise(request, number, status) {
    const before = read();
    holder.inert = true; // 待っている間の書き込みが、案で消えないようにする
    status.hidden = false;
    let answer;
    try { answer = await api('POST', '/stories/revise', { story: before, request, number }); }
    finally { holder.inert = false; status.hidden = true; }
    if (!holder.isConnected) return;
    const count = show(answer.story, before);
    if (count) history.push(before);
    tell(count ? `${answer.note}(${count} か所。まだ保存していません)` : `変更はありませんでした。${answer.note}`);
    result.scrollIntoView({ block: 'nearest' });
  }
  function tell(message) {
    result.hidden = false;
    result.replaceChildren(h('div.row', {}, h('p', { style: 'flex:1' }, message),
      history.length > 0 && h('button', { type: 'button', onclick: () => {
        show(history.pop());
        tell('AI が直す前に戻しました。');
      } }, '元に戻す')));
  }

  function order(label, placeholder, number) {
    const input = h('input', { name: 'order', maxLength: 4000, placeholder, ariaLabel: label });
    const status = h('p.waiting', { hidden: true }, 'AI が直しています。内容によっては1分ほどかかります…');
    const send = button('直してもらう', async () => {
      if (!input.value.trim()) { input.focus(); return; }
      await revise(input.value.trim(), number?.(), status);
    });
    input.addEventListener('keydown', e => {
      if (e.key !== 'Enter' || e.isComposing) return;
      e.preventDefault(); // 保存ボタンの代わりにしない
      send.click();
    });
    return h('div.order', {}, h('span.soft', {}, label), h('div.row', {}, input, send), status);
  }

  let read; // 今の画面の内容を設定の形で返す
  /** 設定を画面に並べる。before があれば、違う項目に印を付けて、その数を返す。 */
  function show(story, before) {
    let changes = 0;
    const same = (a, b) => JSON.stringify(a ?? '') === JSON.stringify(b ?? '');
    const mark = (el, changed) => {
      if (before && changed) { changes += 1; el.classList.add('changed'); }
      return el;
    };
    const people = h('div');
    const rules = h('div');
    const targets = () => ['物語全体', '世界観', '展開', ...[...people.querySelectorAll('[name=name]')].map(i => i.value.trim()).filter(Boolean)];

    function addPerson(p = {}, old = null) {
      const key = p.key ?? [...crypto.getRandomValues(new Uint8Array(4))].map(b => b.toString(16).padStart(2, '0')).join('');
      const item = (label, name, props) => mark(field(label, name, name === 'secrets' ? (p.secrets ?? []).join('\n') : p[name], props), !same(p[name], old?.[name]));
      const box = h('section.panel.person', {},
        h('div.row', {}, h('h3', {}, '登場人物'), h('button.plain.danger.push', { type: 'button', onclick: () => { box.remove(); refreshTargets(); } }, '外す')),
        order('この人物に注文を付ける', '例: 老獪な感じに', () => [...people.children].indexOf(box) + 1),
        item('名前', 'name', { required: true, oninput: () => refreshTargets() }),
        item('名前が分かるまでの呼び方', 'alias', { placeholder: '例: 小屋番の男', note: '空欄なら最初から名前で書く。使うときは、始まりの場面にも名前を書かない' }),
        item('外見', 'look', { rows: 2, note: '絵と語りに使う。空欄で絵を作ると、AI が考えて書き込む' }),
        pictures(key, look => {
          const input = box.querySelector('[name=look]');
          if (!input.value.trim()) { input.value = look; say('AI が考えた外見を書き込みました。まだ保存していません。'); }
        }),
        item('性格・背景', 'personality', { rows: 2 }),
        item('口調', 'voice', { rows: 2 }),
        item('台詞の量', 'length', { placeholder: '例: 1〜2文', note: '1回の返事で話す量。空欄なら場面しだい' }),
        item('台詞の例', 'sample', { rows: 2 }),
        item('目的', 'goal', { rows: 2 }),
        item('他の人物やプレーヤーとの関係', 'relations', { rows: 2 }),
        item('変わるきっかけ', 'arc', { rows: 2, placeholder: '例: 主人公が妹の仇ではなく恩人だと知ったら、憎しみが崩れ、罪悪感から味方になる', note: '何を知るか、何が起きると、心境や態度がどう変わるか。空欄なら、遊んだ成り行きで変わる' }),
        item('この人物だけが知っていること', 'secrets', { rows: 2, note: '1行に1件' }));
      box.dataset.key = key;
      people.append(box);
    }
    function addRule(r = {}) {
      const target = choose('target', r.target, [...new Set([...targets(), ...(r.target ? [r.target] : [])])].map(t => [t, t]), { ariaLabel: '規制の対象' });
      const row = mark(h('div.rule', {}, target,
        choose('kind', r.kind, KINDS.map(k => [k, k]), { ariaLabel: '規制の種類' }),
        h('input', { name: 'text', value: r.text ?? '', ariaLabel: '規制の内容', placeholder: '例: 魔法は使えない' }),
        h('button.plain.danger', { type: 'button', onclick: () => row.remove() }, '外す')), !before?.rules.some(x => same(x, r)));
      rules.append(row);
    }
    function refreshTargets() {
      for (const select of rules.querySelectorAll('[name=target]')) {
        const value = select.value;
        select.replaceChildren(...[...new Set(targets())].map(t => h('option', { value: t, selected: t === value }, t)));
      }
    }
    // 人数が同じなら並び順、違えば名前で、直す前の人物と見比べる
    const olds = before?.characters ?? [];
    story.characters.forEach((p, i) => addPerson(p, olds.length === story.characters.length ? olds[i] : olds.find(o => o.name === p.name)));
    story.rules.forEach(addRule);
    if (before) {
      changes += Math.max(0, olds.length - story.characters.length);
const missing = (from, to) => from.rules.filter(r => !to.rules.some(x => same(x, r))).length;
      changes += Math.max(0, missing(before, story) - missing(story, before)); // 減った規制
    }

    const values = (box, names) => Object.fromEntries(names.map(n => [n, box.querySelector(`[name=${n}]`).value.trim()]));
    const item = (label, name, props) => mark(field(label, name, name === 'plot' ? story.plot.join('\n') : story[name], props), !same(story[name], before?.[name]));
    const form = h('form', { onsubmit: action(async () => {
      await api(id === 'new' ? 'POST' : 'PUT', '/stories' + (id === 'new' ? '' : '/' + id), read());
      if (id === 'new') draft = null;
      say('保存しました。');
      location.hash = '#/stories';
    }) },
      item('題名', 'title', { required: true }),
      item('世界観', 'world', { rows: 4, note: '時代、場所、状況' }),
      item('始まりの場面', 'opening', { rows: 4, required: true, note: '最初に表示する文章' }),
      item('プレーヤーの役', 'player_role', { note: '物語の中での立場。空欄でもよい' }),
      item('語りの口調', 'narrator_voice', { placeholder: '例: 淡々とした短い文', note: '地の文だけに使う。台詞は人物ごとの口調のまま' }),
      item('語りの量', 'narrator_length', { placeholder: '例: 300〜500字', note: '1回の返事での地の文の量。空欄なら台詞と合わせて150〜400字ほど' }),
      item('画風', 'art_style', { placeholder: '例: 淡い水彩', note: '表紙と人物の絵で共通に使う' }),
      h('span.soft', {}, '表紙'), pictures(''), painter,
      item('世の中が変わるきっかけ', 'world_arc', { rows: 2, placeholder: '例: 神託が偽物だと広まったら、村人は教会を疑い始める', note: '何が起きると、世界や集団の考え方がどう変わるか。空欄でもよい' }),
      item('展開', 'plot', { rows: 4, note: '起こしたい出来事を順に、1行に1件' }),
      mark(h('label', {}, '展開の強さ', choose('mode', story.mode, MODES)), !same(story.mode, before?.mode)),
      mark(h('label', {}, '展開の速さ', h('span.soft', {}, '1回の返事で、話をどこまで進めるか'), choose('pace', story.pace, PACES)), !same(story.pace, before?.pace)),
      mark(h('label', {}, 'モブ', h('span.soft', {}, '見張りの兵や宿の客など、下の登場人物にいない脇役を、語り手が出してよいか'), choose('extras', story.extras, EXTRAS)), !same(story.extras, before?.extras)),
      h('h2', {}, '登場人物'), people, h('button', { type: 'button', onclick: () => addPerson() }, '登場人物を加える'),
      h('h2', {}, '規制'), rules, h('button', { type: 'button', onclick: () => addRule() }, '規制を加える'),
      h('div.bar', {}, h('button.main', {}, '保存する'), h('a.button', { href: '#/stories' }, '戻る'),
        sessions > 0 && h('span.soft', {}, `始めているセッション ${sessions} 件に効くのは、絵、語りの口調と量、台詞の量、展開の速さ、モブだけです。`)));
    read = () => ({
      ...values(form, STORY_FIELDS),
      plot: lines(form.querySelector('[name=plot]').value),
      characters: [...people.children].map(box => ({
        ...values(box, PERSON_FIELDS), key: box.dataset.key, secrets: lines(box.querySelector('[name=secrets]').value),
      })),
      rules: [...rules.children].map(row => values(row, ['target', 'kind', 'text'])),
    });
    holder.replaceChildren(h('div.panel', {}, order('物語全体に注文を付ける', '例: 登場人物をすべて男性に')), form);
    return changes;
  }
  show(story);
  return [h('div.head', {}, h('h1', {}, id === 'new' ? (draft ? '下書きを直す' : '新しい物語') : story.title)), result, holder];
}

// プロファイルとセッション

function profileDialog(profile, done) {
  const box = h('dialog', { onclose: () => box.remove() }, h('form', { onsubmit: action(async event => {
    const data = Object.fromEntries(new FormData(event.target));
    const saved = await api(profile ? 'PUT' : 'POST', '/profiles' + (profile ? '/' + profile.id : ''), data);
    box.close();
    await done(saved.id);
  }) },
    h('h2', {}, profile ? 'プロファイルを直す' : '新しいプロファイル'),
    field('表示名', 'label', profile?.label, { required: true, note: '一覧で見分けるための名前' }),
    field('物語の中での名前', 'name', profile?.name, { note: '登場人物からの呼ばれ方' }),
    field('人物像', 'persona', profile?.persona, { rows: 4, note: '外見、性格、背景。空欄でもよい' }),
    profile?.sessions > 0 && h('p.soft', { style: 'margin-top:10px' }, '始めているセッションの設定は変わりません。'),
    h('div.row', { style: 'margin-top:18px' }, h('button.main', {}, '保存する'), h('button', { type: 'button', onclick: () => box.close() }, 'やめる'))));
  document.body.append(box);
  box.showModal();
}

async function playPage() {
  const [profiles, stories] = await Promise.all([api('GET', '/profiles'), api('GET', '/stories')]);
  const select = async id => { localStorage.setItem('profile', id); await render(); };
  const add = h('button', { type: 'button', onclick: () => profileDialog(null, select) }, 'プロファイルを作る');
  if (!profiles.length) {
    return [h('div.head', {}, h('h1', {}, 'プレーヤーと続き')), h('div.empty', {}, h('p', { style: 'margin-bottom:12px' }, 'まず、物語の中で演じる人物のプロファイルを作ってください。'), add)];
  }
  const profile = profiles.find(p => p.id === Number(localStorage.getItem('profile'))) ?? profiles[0];
  const sessions = await api('GET', `/profiles/${profile.id}/sessions`);
  const groups = stories.map(s => ({ story: s, title: s.title, sessions: sessions.filter(x => x.story_id === s.id) }));
  const orphans = Map.groupBy(sessions.filter(x => !stories.some(s => s.id === x.story_id)), x => x.story_title);
  for (const [title, list] of orphans) groups.push({ title, sessions: list });
  groups.sort((a, b) => (b.sessions[0]?.updated_at ?? 0) - (a.sessions[0]?.updated_at ?? 0));

  return [
    h('div.head', {}, h('h1', {}, 'プレーヤーと続き'), add),
    h('div.panel', {},
      h('label', { style: 'margin:0 0 10px' }, 'プロファイル', choose('profile', profile.id, profiles.map(p => [p.id, p.label]), { onchange: e => select(e.target.value) })),
      h('div.row', {}, h('span.soft.clip', { style: 'flex:1' }, [profile.name, profile.persona].filter(Boolean).join(' / ') || '名前と人物像は未設定'),
        h('button', { type: 'button', onclick: () => profileDialog(profile, select) }, '編集'),
        button('削除', async () => {
          if (!confirm(`プロファイル「${profile.label}」を削除しますか?元に戻せません。\n\nセッション ${profile.sessions} 件も、会話と記憶ごと消えます。物語は残ります。`)) return;
          await api('DELETE', `/profiles/${profile.id}`); await render();
        }, '.danger'))),
    h('h2', {}, '物語ごとのセッション'),
    groups.length ? groups.map(g => h('article.panel', {},
      h('div.row', {}, h('h3', {}, g.title), !g.story && h('span.soft', {}, '物語は削除済み'),
        g.story && button('新しく始める', async () => {
          const { id } = await api('POST', `/profiles/${profile.id}/stories/${g.story.id}/sessions`);
          location.hash = `#/session/${id}`;
        }, '.push')),
      g.sessions.length > 0 && h('ul.sessions', {}, g.sessions.map(s => h('li', {},
        h('div.row', {}, h('strong', {}, s.title), h('span.soft', {}, `${date(s.updated_at)} / ${s.turns} ターン`),
          h('a.button.push', { href: `#/session/${s.id}` }, '続きから'),
          button('名前', async () => {
            const title = prompt('セッションの名前', s.title);
            if (title?.trim()) { await api('PUT', `/sessions/${s.id}`, { title }); await render(); }
          }, '.plain'),
          button('削除', async () => {
            if (!confirm(`「${g.title} ${s.title}」を削除しますか?元に戻せません。\n\n${s.turns} ターンの会話と記憶が消えます。`)) return;
            await api('DELETE', `/sessions/${s.id}`); await render();
          }, '.plain.danger')),
        h('p.soft.clip', {}, s.excerpt))))))
      : h('p.empty', {}, 'まだ物語がありません。', h('a', { href: '#/stories' }, '物語を作る')),
  ];
}

// 会話

/** 返事を段落に分ける。names はサーバーが返す名前の一覧で、長い順。open があれば、名前を押せるようにする。 */
function prose(text, names, open, images = []) {
  // 登場人物にいない人物の台詞。「彼は「…」」のような地の文と区別するため、行の全体が 呼び方「台詞」 のときだけ
  const extra = line => line.match(/^([^\s「」『』（）、。…]{1,20}(?<![はがもをにでとの]))\s*(「[^」]*」)$/);
  const link = (name, person, props) => h('button.name', { type: 'button', title: `${name}について分かっていること`, onclick: action(() => open(person)), ...props }, name);
  const found = names.filter(n => n.pattern);
  const pattern = open && found.length > 0 && new RegExp(found.map(n => n.pattern).join('|'), 'g');
  const linked = line => {
    if (!pattern) return [line];
    const parts = [];
    let from = 0;
    for (const match of line.matchAll(pattern)) {
      parts.push(line.slice(from, match.index), link(match[0], found.find(n => n.text === match[0]).person, { tabIndex: -1 }));
      from = match.index + match[0].length;
    }
    return [...parts, line.slice(from)];
  };
  return h('div.prose', {}, lines(text).map(line => {
    const name = names.find(n => line.startsWith(n.text) && /^\s*[「『]/.test(line.slice(n.text.length)));
    return name ? h('p.line', {}, picture(images[name.person], 'face'), h('b', {}, open ? link(name.text, name.person) : name.text), linked(line.slice(name.text.length).trim()))
      : extra(line) ? h('p.line', {}, h('b', {}, extra(line)[1]), linked(extra(line)[2])) : h('p', {}, linked(line));
  }));
}

// 台詞の「」か、展開の指示の【展開：】か、内心の（）。roleplay/prompt.py の MARKS と同じ形にしておく
const MARKS = /「[^」]*」|【展開[：:][^】]*(?:】|$)|[（(](?:[^（()）]|[（(][^（()）]*[）)])*(?:[）)]|$)/g;

const MARK_STYLES = { '「': 'span.said', '【': 'span.lead' };

/** プレーヤーの発言。台詞、行動、内心、展開の指示を見分けられるようにする。 */
function mine(text) {
  const parts = [];
  let from = 0;
  for (const match of text.matchAll(MARKS)) {
    parts.push(text.slice(from, match.index), h(MARK_STYLES[match[0][0]] ?? 'span.thought', {}, match[0]));
    from = match.index + match[0].length;
  }
  return h('div.mine', {}, ...parts, text.slice(from));
}

// 保存する発言は「台詞」、行動、（内心）、【展開：指示】の形。入力の ＊行動＊ は、送るときにこの形へ直す。
const FREE_MARKS = new RegExp(`${MARKS.source}|[＊*]([^＊*\\n]*)(?:[＊*]|$)`, 'gm');
const wrapSaid = t => `「${t.replace(/^「([^「」]*)」?$/, '$1').replaceAll('「', '『').replaceAll('」', '』')}」`;
const join = texts => texts.reduce((all, t) => all + (!all || /[」）】]$/.test(all) || /^[「（【]/.test(t) ? '' : '\n') + t, '');

/** 自由な欄の文章を、保存する形にする。記号のない部分は会話。「」を使っていれば小説風とみなし、行動にする。 */
function fromFree(text) {
  const marks = [...text.matchAll(FREE_MARKS)];
  if (marks.some(m => m[0][0] === '「')) return text.replace(FREE_MARKS, (all, act) => act ?? all).trim();
  const parts = [];
  let from = 0;
  const said = t => { if (/[^\s。、]/.test(t)) parts.push(wrapSaid(t.trim())); };
  for (const m of marks) {
    said(text.slice(from, m.index));
    parts.push((m[1] ?? m[0]).trim());
    from = m.index + m[0].length;
  }
  said(text.slice(from));
  return join(parts.filter(Boolean));
}

/** 保存した発言を、自由な欄で書いたときの形に戻す。 */
function toFree(text) {
  const marks = [...text.matchAll(MARKS)];
  if (marks.some(m => m[0][0] === '「')) return text;
  const act = t => t.replace(/[^\n]+/g, line => line.trim() && `＊${line.trim()}＊`);
  let free = '', from = 0;
  for (const m of marks) {
    free += act(text.slice(from, m.index)) + m[0];
    from = m.index + m[0].length;
  }
  return free + act(text.slice(from));
}

const PARTS = {
  free: { label: '自由', hint: '話す言葉、＊行動＊、（内心）', wrap: fromFree },
  said: { label: '会話', hint: '口に出す言葉', wrap: wrapSaid },
  act: { label: '行動', hint: 'すること、表情', wrap: t => t.replace(/^[＊*]([^＊*]*)[＊*]$/, '$1') },
  thought: { label: '内心', hint: '伝わらない気持ち', wrap: t => `（${t.replace(/^[（(]([^（()）]*)[）)]$/, '$1').replace(/[（(]/g, '〔').replace(/[）)]/g, '〕')}）` },
  lead: { label: '展開', hint: '物語に起こしたいこと', wrap: t => `【展開：${t.replace(/^【展開[：:]([^【】]*)】?$/, '$1').replaceAll('【', '〔').replaceAll('】', '〕')}】` },
};

/** 自由に書く欄と、種類の付いた欄を並べた入力。上から順につなげて、1つの発言にする。書きかけは key で残す。 */
function composer(key, submit) {
  let last = null; // 最後に使った欄
  const box = h('div.parts', { onfocusin: event => { if (event.target.matches('textarea')) last = event.target; } });
  let parts = [];
  try { parts = JSON.parse(sessionStorage.getItem(key)) ?? []; } catch { /* 読めない書きかけは捨てる */ }
  const save = () => sessionStorage.setItem(key, JSON.stringify(parts));
  const text = () => join(parts.map(p => [p.kind, p.text.trim()]).filter(([, t]) => t).map(([kind, t]) => PARTS[kind].wrap(t)).filter(Boolean));
  const focus = (i = 0) => box.querySelectorAll('textarea')[i]?.focus({ preventScroll: true });
  function set(next) {
    parts = next.length ? next : [{ kind: 'free', text: '' }];
    save();
    box.replaceChildren(...parts.map((p, i) => {
      const { label, hint } = PARTS[p.kind];
      const alone = parts.length === 1 && p.kind === 'free';
      return h('div.part', {}, !alone && h('span.kind', {}, label),
        h('textarea', {
          rows: alone ? 2 : 1, maxLength: 4000, ariaLabel: alone ? '発言' : `${i + 1}番目の${label}`, placeholder: hint, value: p.text,
          oninput: e => { p.text = e.target.value; save(); },
          onkeydown: enterToSend(submit),
        }),
        !alone && h('button.plain', { type: 'button', ariaLabel: `${i + 1}番目の${label}を消す`, onclick: () => {
          set(parts.filter(other => other !== p));
          focus(Math.max(0, i - 1));
        } }, '×'));
    }));
  }
  /** スマホでは打ちにくい ＊ を、書いている位置に入れる。文字を選んでいれば、両側に付ける。 */
  function star() {
    const target = last?.isConnected ? last : [...box.querySelectorAll('textarea')].at(-1);
    target.focus({ preventScroll: true });
    const chosen = target.value.slice(target.selectionStart, target.selectionEnd);
    document.execCommand('insertText', false, chosen ? `＊${chosen}＊` : '＊');
  }
  const add = h('div.add', {}, h('button', { type: 'button', ariaLabel: '＊を入れる', title: '行動を囲む ＊ を入れる',
    onpointerdown: event => event.preventDefault(), onmousedown: event => event.preventDefault(), // 押しても、スマホのキーボードを閉じない
    onclick: star }, '＊'), ['said', 'act', 'thought', 'lead', 'free'].map(kind => h('button', { type: 'button', onclick: () => {
    // 何も書いていない自由な欄だけなら、それを置き換える
    set([...(parts.length === 1 && parts[0].kind === 'free' && !parts[0].text.trim() ? [] : parts), { kind, text: '' }]);
    focus(parts.length - 1);
    box.scrollTop = box.scrollHeight;
  } }, `＋${PARTS[kind].label}`)));
  set(parts.filter(p => PARTS[p?.kind] && typeof p.text === 'string'));
  return { box, add, text, set, focus, get parts() { return parts; } };
}

/** サーバーが書く文章を受け取り、届くたびに全文を onText へ渡す。失敗したら、その理由を返す。 */
async function stream(path, body, onText) {
  let failure = '接続が途中で切れました。画面を読み込み直してください。';
  try {
    const response = await fetch('/api' + path, {
      method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body),
    });
    if (!response.ok) throw new Error((await response.json()).error);
    let text = '', buffer = '';
    const reader = response.body.pipeThrough(new TextDecoderStream()).getReader();
    for (;;) {
      const { value, done } = await reader.read();
      if (done) break;
      buffer += value;
      const parts = buffer.split('\n');
      buffer = parts.pop();
      for (const part of parts) {
        const event = JSON.parse(part);
        if (event.error) failure = event.error;
        if (event.done) failure = '';
        if (event.text) text += event.text;
      }
      if (text) onText(text);
    }
  } catch (error) { failure = error.message || failure; }
  return failure;
}

async function sessionPage(id, token) {
  let session = await api('GET', `/sessions/${id}`);
  let writing = false;
  const log = h('div', { ariaLive: 'polite' });
  const input = composer(`parts-${id}`, () => form.requestSubmit());
  const sendButton = h('button.main', {}, '送る');
  const askButton = h('button', { type: 'button', onclick: () => openAsk() }, '語り手に質問');
  const setInput = text => input.set([{ kind: 'free', text }]);

  function draw() {
    const last = session.turns.at(-1).n;
    log.replaceChildren(...session.turns.map(t => h('section.turn', {},
      t.player && mine(t.player), prose(t.reply, session.names, person => openPerson(id, person, t.n), session.images.people),
      session.questions.filter(q => q.turn === t.n).map(q => answer(q.question, h('div', {}, q.answer),
        h('button.plain.danger', { type: 'button', disabled: writing, onclick: action(() => forget(q)) }, '消す'))),
      h('div.tools', {},
        t.n === last && t.n > 0 && h('button.plain', { type: 'button', disabled: writing, onclick: event => retry(t, event.target.parentElement) }, '返事を作り直す'),
        t.n < last && h('button.plain', { type: 'button', disabled: writing, onclick: action(() => rewind(t.n)) }, 'ここまで戻る')))));
  }

  /** 語り手への質問と答え。物語の文章と見分けられるようにする。 */
  function answer(question, body, tools) {
    return h('aside.answer', { ariaLabel: '語り手への質問' }, h('div.row', {}, h('b', {}, '語り手への質問'), h('span.push', {}, tools)), h('p.asked', {}, question), body);
  }

  async function forget(q) {
    if (!confirm('この質問と答えを消しますか?元に戻せません。\n\n答えた設定は、この後の返事に使われなくなります。')) return;
    await api('DELETE', `/sessions/${id}/questions/${q.id}`);
    session = await api('GET', `/sessions/${id}`);
    draw();
  }

  let question = ''; // 語り手への質問。失敗したら、書いたものを残してもう一度出す
  function openAsk() {
    if (writing) return;
    draw();
    const text = h('textarea', { rows: 2, maxLength: 1000, value: question, ariaLabel: '語り手への質問', placeholder: '例: 誰も外へ出ないのはなぜ?',
      oninput: () => { question = text.value; },
      onkeydown: enterToSend(() => form.requestSubmit()) });
    const form = h('form.retry', { onsubmit: event => { event.preventDefault(); if (question.trim()) ask(); else text.focus(); } },
      h('label', {}, '語り手への質問', h('span.soft', {}, '物語は進まない。登場人物にも聞こえない'), text),
      h('div.row', {}, h('button.main', {}, '質問する'), h('button', { type: 'button', onclick: () => { question = ''; draw(); input.focus(); } }, 'やめる')));
    log.append(form);
    text.focus({ preventScroll: true });
    toBottom();
  }

  function setWriting(on) {
    writing = on;
    sendButton.disabled = askButton.disabled = on;
  }

  async function ask() {
    if (writing) return;
    setWriting(true);
    draw();
    const body = h('div.waiting', {}, '答えを書いています…');
    log.append(answer(question.trim(), body));
    toBottom();
    const failure = await stream(`/sessions/${id}/questions`, { question: question.trim() }, text => {
      const follow = atBottom();
      body.className = '';
      body.textContent = text;
      if (follow) toBottom();
    });
    setWriting(false);
    if (failure) say(failure);
    else question = '';
    try { session = await api('GET', `/sessions/${id}`); } catch (error) { say(error.message); }
    if (token !== page) return;
    draw();
    if (failure) openAsk();
    else if (!document.querySelector('dialog[open]') && !document.activeElement?.matches('input, textarea, select')) input.focus();
  }

  let order = ''; // 作り直しの注文。失敗したら、書いたものを残してもう一度出す
  function retry(turn, tools) {
    const text = h('textarea', { rows: 2, maxLength: 1000, value: order, ariaLabel: 'どう直すか', placeholder: '例: 手紙はもう渡してある',
      oninput: () => { order = text.value; },
      onkeydown: enterToSend(() => again.requestSubmit()) });
    const again = h('form.retry', { onsubmit: event => { event.preventDefault(); write(turn.player, true); } },
      h('label', {}, 'どう直すか', h('span.soft', {}, '空欄なら、注文なしで書き直す'), text),
      h('div.row', {}, h('button.main', {}, '作り直す'), h('button', { type: 'button', onclick: () => { order = ''; draw(); input.focus(); } }, 'やめる')));
    tools.replaceWith(again);
    text.focus({ preventScroll: true });
    toBottom(); // 作り直せるのは最後の返事だけなので、一番下まで送れば、下に固定した入力欄に隠れない
  }

  async function rewind(to) {
    const last = session.turns.at(-1).n;
    if (!confirm(`ここまで戻りますか?元に戻せません。\n\nこの後の ${last - to} ターンの会話と、その間の記憶が消えます。`)) return;
    const next = session.turns.find(t => t.n === to + 1).player;
    await api('POST', `/sessions/${id}/rewind`, { to });
    session = await api('GET', `/sessions/${id}`);
    if (!input.text()) setInput(toFree(next));
    draw();
    input.focus();
  }

  const atBottom = () => innerHeight + scrollY > document.documentElement.scrollHeight - 160;
  const toBottom = () => scrollTo({ top: document.documentElement.scrollHeight });

  async function write(player, again) {
    if (writing) return;
    setWriting(true);
    draw();
    if (again) [...log.children].findLast(e => e.matches('.turn')).remove();
    const waiting = h('p.waiting', {}, '続きを書いています…');
    let body = waiting;
    const live = h('section.turn', {}, mine(player), body);
    log.append(live);
    const sent = input.parts;
    if (!again) setInput('');
    toBottom();
    const failure = await stream(`/sessions/${id}/turns`, { player, again, order: again ? order.trim() : '' }, text => {
      const follow = atBottom();
      const next = prose(text, session.names, null, session.images.people);
      body.replaceWith(next);
      body = next;
      if (follow) toBottom();
    });
    setWriting(false);
    if (failure) {
      say(failure);
      if (!again && !input.text()) input.set(sent);
    }
    try { session = await api('GET', `/sessions/${id}`); } catch (error) { say(error.message); }
    // 接続だけが切れて、返事は保存されていた場合
    if (failure && !again && session.turns.at(-1).player === player && input.text() === player) setInput('');
    if (token !== page) return;
    draw();
    if (failure && again) [...log.querySelectorAll('.tools')].at(-1).querySelector('button')?.click();
    else order = '';
    // 人物の情報を見ているときや、欄を書いている途中なら動かさない
    if (!document.querySelector('dialog[open]') && !document.activeElement?.matches('input, textarea, select')) input.focus();
  }

  const form = h('form', { onsubmit: event => {
    event.preventDefault();
    const text = input.text();
    if (text.length > 4000) say('発言は 4000 字までです。');
    else if (text) write(text, false);
    else input.focus();
  } }, input.box, h('div.row', {}, input.add, askButton, sendButton));
  draw();
  requestAnimationFrame(() => { toBottom(); input.focus(); });
  return [
    h('div.head', {}, h('div', {}, h('h1', {}, session.story.title), h('p.soft', {}, `${session.title} / ${session.player}`)),
      h('button', { type: 'button', onclick: action(() => openMemory(id)) }, '記憶')),
    picture(session.images.cover, 'cover'),
    log,
    h('div.compose', {}, form, h('p.soft', {}, keyNote, llmNote)),
  ];
}

/** at ターン目までに、プレーヤーに分かっている人物の情報を出す。 */
async function openPerson(id, index, at) {
  const load = () => api('GET', `/sessions/${id}/people/${index}?at=${at}`);
  const when = n => h('span.soft', {}, n ? `ターン ${n}` : '始まりの場面');
  const box = h('dialog', { onclose: () => box.remove(), onclick: event => { if (event.target === box) box.close(); } });
  function draw(p) {
    box.replaceChildren(
      h('div.row', {}, h('h2', { style: 'margin:0' }, p.name), h('button.push', { type: 'button', onclick: () => box.close() }, '閉じる')),
      picture(p.image, 'portrait', p.name) ?? '',
      h('p.soft', {}, `${at ? `ターン ${at}` : '始まりの場面'}の時点で、プレーヤーに分かっていること`),
      h('h2', {}, '分かっていること'),
      p.facts.length ? h('ul.known', {}, p.facts.map(f => h('li', {}, f.text, ' ', when(f.n)))) : h('p.soft', {}, 'まだありません。'),
      p.busy ? h('p.waiting', {}, '会話を読み直しています…')
        : p.pending > 0 ? h('div.row', { style: 'margin-top:8px' }, h('span.soft', {}, `最近の ${p.pending} ターンは、まだ読み直していません。`), button('今すぐ読み直す', update)) : '',
      p.error && !p.busy ? h('p.bad', {}, `前回の読み直しに失敗しました。${p.error}`) : '',
      ...(p.first ? [h('h2', {}, '初めて出てきた場面'), h('p', {}, p.first.text, ' ', when(p.first.n))] : []),
      ...(p.speech.length ? [h('h2', {}, '最近の台詞'), h('ul.known', {}, p.speech.map(s => h('li', {}, s.text, ' ', when(s.n))))] : []));
  }
  async function follow(p) {
    draw(p);
    while (p.busy && box.isConnected) {
      await new Promise(resolve => setTimeout(resolve, 1000));
      p = await load();
      if (!p.busy) draw(p);
    }
  }
  async function update() {
    await api('POST', `/sessions/${id}/memory/update`);
    await follow(await load());
  }
  const person = await load();
  document.body.append(box);
  draw(person);
  box.showModal();
  if (person.busy) follow(person).catch(error => say(error.message));
}

async function openMemory(id) {
  if (!confirm('登場人物の秘密や、この先の展開が見えることがあります。開きますか?')) return;
  const box = h('dialog', { onclose: () => { clearInterval(timer); box.remove(); } });
  let editing = false;
  const path = `/sessions/${id}`;

  function factForm(memory, fact, holder) {
    editing = true;
    const people = [...new Set(['プレーヤー', ...memory.characters, ...(fact?.knowers ?? [])])];
    const close = () => { editing = false; return refresh(); };
    holder.replaceChildren(h('form', { onsubmit: action(async event => {
      const data = new FormData(event.target);
      await api(fact ? 'PUT' : 'POST', `${path}/facts${fact ? '/' + fact.id : ''}`, { content: data.get('content'), knowers: data.getAll('knowers') });
      await close();
    }) },
      field('内容', 'content', fact?.content, { required: true, maxLength: 500 }),
      h('div.row', { style: 'margin:8px 0' }, h('span.soft', {}, '知っている人物'), people.map(name => h('label', { style: 'margin:0;font-weight:400' },
        h('input', { type: 'checkbox', name: 'knowers', value: name, checked: fact?.knowers.includes(name) ?? false, style: 'width:auto;margin:0 4px 0 0' }), name))),
      h('div.row', {}, h('button.main', {}, '保存する'), h('button', { type: 'button', onclick: close }, 'やめる'))));
  }

  function stateForm(s, holder) {
    editing = true;
    const close = () => { editing = false; return refresh(); };
    holder.replaceChildren(h('form', { onsubmit: action(async event => {
      await api('PUT', `${path}/states`, { subject: s.subject, text: new FormData(event.target).get('text') });
      await close();
    }) },
      field(`${s.label}の今`, 'text', s.history.at(-1)?.text, { rows: 3, maxLength: 500, note: '空欄なら設定のままに戻る' }),
      h('div.row', {}, h('button.main', {}, '保存する'), h('button', { type: 'button', onclick: close }, 'やめる'))));
  }

  async function refresh() {
    const m = await api('GET', `${path}/memory`);
    if (editing || !box.isConnected) return;
    const top = box.scrollTop;
    const summary = h('textarea', { rows: 4, name: 'text', value: m.summary, ariaLabel: 'あらすじ', oninput: () => { editing = true; saveSummary.hidden = false; } });
    const saveSummary = button('あらすじを保存する', async () => {
      await api('PUT', `${path}/summary`, { text: summary.value }); editing = false; await refresh();
    });
    saveSummary.hidden = true;
    const extra = h('div');
    box.replaceChildren(
      h('div.row', {}, h('h2', { style: 'margin:0' }, '記憶'), h('button.push', { type: 'button', onclick: () => box.close() }, '閉じる')),
      h('div.row', { style: 'margin:8px 0' },
        h('span', { className: m.busy ? 'waiting' : 'soft' }, m.busy ? '会話を読み直しています…' : m.pending ? `まだ読み直していない会話: ${m.pending} ターン(返事には使われます)` : '最新の会話まで読み直しています。'),
        !m.busy && m.pending > 0 && button('今すぐ読み直す', async () => { await api('POST', `${path}/memory/update`); await refresh(); })),
      ...(m.error ? [h('p.bad', {}, `前回の更新に失敗しました。次の機会にやり直します。${m.error}`)] : []),
      h('h2', {}, 'あらすじ'), h('p.soft', {}, m.summary ? '古い会話をまとめたものです。' : '会話が長くなると、古い部分がここにまとまります。'), summary, saveSummary,
      h('h2', {}, '心境と世の中の変化'), h('p.soft', {}, '設定より優先して返事に使います。会話を読み直したときに、変わった分だけ加わります。'),
      ...m.states.map(s => {
        const now = s.history.at(-1);
        const past = s.history.slice(0, -1).toReversed();
        const note = v => h('span.soft', {}, ` ターン ${v.source}${v.reason ? ` / ${v.reason}` : ''}${v.manual ? ' / 手で修正' : ''}`);
        const holder = h('div.fact', {}, h('div.row', {}, h('b', {}, s.label),
          h('button.plain.push', { type: 'button', onclick: () => stateForm(s, holder) }, '直す')),
          h('p', {}, now?.text || h('span.soft', {}, '始めたときの設定のまま'), now ? note(now) : ''),
          past.length ? h('details', {}, h('summary.soft', {}, `前の状態 ${past.length} 件`),
            h('ul.known', {}, past.map(v => h('li', {}, v.text || '設定のまま', note(v))))) : '');
        return holder;
      }),
      h('h2', {}, `事実 ${m.facts.length} 件`),
      ...m.facts.toReversed().map(f => {
        const holder = h('div.fact', {}, h('p', {}, f.content), h('div.row', {},
          h('span.soft', {}, `知っている人物: ${f.knowers.join('、') || 'なし'} / ターン ${f.source}${f.manual ? ' / 手で修正' : ''}`),
          h('button.plain.push', { type: 'button', onclick: () => factForm(m, f, holder) }, '直す'),
          button('消す', async () => { await api('DELETE', `${path}/facts/${f.id}`); await refresh(); }, '.plain.danger')));
        return holder;
      }),
      extra, h('button', { type: 'button', onclick: event => { event.currentTarget.hidden = true; factForm(m, null, extra); } }, '事実を加える'),
      ...(m.plot.length ? [h('h2', {}, '展開'), h('ol.plot', {}, m.plot.map(p => h('li' + (p.done ? '.done' : ''), {}, p.text)))] : []));
    box.scrollTop = top;
  }
  document.body.append(box);
  const timer = setInterval(() => refresh().catch(() => {}), 3000);
  try { await refresh(); box.showModal(); } catch (error) { box.dispatchEvent(new Event('close')); throw error; }
}

// 画面の切り替え

let page = 0;
async function render() {
  const token = ++page;
  const [, kind = 'play', id] = (location.hash || '#/play').split('/');
  document.querySelectorAll('dialog').forEach(d => d.close());
  document.querySelectorAll('[data-nav]').forEach(a => a.classList.toggle('on', a.dataset.nav === kind || (kind === 'session' && a.dataset.nav === 'play')));
  let content;
  try {
    content = kind === 'stories' ? await (id ? storyPage(id) : storiesPage())
      : kind === 'session' ? await sessionPage(Number(id), token) : await playPage();
  } catch (error) { content = [h('p.empty', {}, error.message)]; }
  if (token !== page) return;
  document.body.classList.toggle('chatting', kind === 'session');
  main.replaceChildren(...shown(content));
}
addEventListener('hashchange', () => { scrollTo(0, 0); render(); });
api('GET', '/place').then(answer => {
  place = answer;
  if (place.here && place.address) { watchKnocks(); setInterval(watchKnocks, 2000); }
}).catch(() => {}).finally(loadLLM);
useSettings({ enter_sends: true });
api('GET', '/settings').then(useSettings).catch(error => say(error.message)).finally(render);

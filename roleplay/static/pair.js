// 許可されていない機器に出す画面。PC に許可を求め、許可されたら遊ぶ画面を開く。
const note = document.getElementById('note'), code = document.getElementById('code'), ask = document.getElementById('ask');

async function post(path, body = {}) {
  const response = await fetch(path, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) });
  const data = await response.json().catch(() => ({}));
  if (!response.ok) throw new Error(data.error ?? 'つながりませんでした。');
  return data;
}

function stop(message) {
  note.textContent = message;
  code.hidden = true;
  ask.hidden = false;
  ask.disabled = false;
}

ask.addEventListener('click', async () => {
  ask.disabled = true;
  try {
    const mine = await post('/pair');
    code.textContent = mine.code;
    code.hidden = false;
    ask.hidden = true;
    note.textContent = 'PC の画面に同じ番号が出ていたら、「許可する」を押してください。';
    for (;;) {
      await new Promise(done => setTimeout(done, 1500));
      let state;
      try { ({ state } = await post('/pair/state', { secret: mine.secret })); } catch { continue; } // 一時的に切れても待つ
      if (state === 'allowed') return location.reload();
      if (state === 'gone') return stop('許可されなかったか、時間が切れました。');
    }
  } catch (error) { stop(error instanceof TypeError ? 'PC につながりません。llm-roleplay が動いているか確かめてください。' : error.message); }
});

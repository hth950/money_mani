// Only an explicit owner action requests a broker refresh. Poll the saved state.
(() => {
  const button = document.querySelector('#kis-refresh');
  const note = document.querySelector('#kis-progress');
  if (!button || !note) return;
  const idle = message => {
    note.textContent = message;
    button.disabled = false;
  };
  const request = async (path, method = 'GET') => {
    const response = await fetch('/api/portfolio/' + path, {
      method, cache: 'no-store', redirect: 'error',
      headers: {Accept: 'application/json'}
    });
    if (!response.ok) throw new Error();
    return response.json();
  };
  async function monitor(attempt = 0) {
    try {
      const snapshot = await request('status?summary=true');
      const phase = snapshot.markets.map(m => m.status).join(',');
      const fetching = snapshot.markets.some(m => m.status === 'fetching');
      if (!snapshot.busy || (!fetching && phase !== button.dataset.phase)) {
        window.location.reload();
        return;
      }
      if (attempt >= 126) return idle('조회가 길어지고 있습니다. 잠시 후 화면을 다시 확인해 주세요.');
      const analyzing = snapshot.markets.some(m => m.status === 'analyzing');
      note.textContent = analyzing ? '잔고를 확인했습니다. 종목별 추세와 기업 소식을 살펴보고 있습니다.' : '한투 잔고를 확인하고 있습니다.';
      window.setTimeout(() => monitor(attempt + 1), attempt < 4 ? 1250 : 5000);
    } catch {
      idle('진행 상태를 확인할 수 없습니다. 연결과 로그인 상태를 확인해 주세요.');
    }
  }
  button.addEventListener('click', async () => {
    button.disabled = true;
    note.textContent = '한투에 잔고 조회를 요청하고 있습니다.';
    try {
      const result = await request('refresh', 'POST');
      if (result.busy) return monitor();
      idle(result.message);
    } catch {
      idle('잔고 조회를 시작할 수 없습니다. 연결과 로그인 상태를 확인해 주세요.');
    }
  });
  if (button.dataset.busy === 'yes') monitor();
})();

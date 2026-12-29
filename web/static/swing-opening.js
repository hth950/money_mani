// Read the same saved view as a manual refresh. No price, model or action endpoint is invoked.
(() => {
  for (const panel of document.querySelectorAll('[data-open-market]')) {
    const bell = Date.parse(panel.dataset.bell);
    const offset = Date.parse(panel.dataset.serverTime) - Date.now();
    if (!Number.isFinite(bell) || !Number.isFinite(offset)) continue;
    const now = () => Date.now() + offset;
    const waiting = () => [...panel.querySelectorAll(
      '[data-open-ticker]:is([data-status="scheduled"], [data-status="pending"], [data-status="paused"])'
    )];
    // Give the scheduler time to finish each pass. Stop as soon as all names have a result.
    const instants = [12, 80, 150, 335, 410, 1300, 1400, 1810].map(s => bell + 1000 * s);
    let timer, next, fetching = false;
    function schedule() {
      next = instants.find(at => at > now());
      if (next && waiting().length) {
        timer = window.setTimeout(update, next - now());
      } else {
        document.removeEventListener('visibilitychange', resume);
      }
    }
    async function update() {
      if (document.hidden || fetching) return;
      fetching = true;
      try {
        const response = await fetch('/api/swing', {cache: 'no-store', redirect: 'error'});
        if (!response.ok) return;
        const body = await response.json();
        const venue = body.markets.find(m => m.market === panel.dataset.openMarket);
        if (!venue || !venue.active || venue.session !== panel.dataset.openSession ||
            venue.recommendations.opening_at !== panel.dataset.bell) return;
        if (venue.phase === 'live') {
          const badge = panel.querySelector(':scope > .s-row .s-frozen');
          if (badge) {
            badge.classList.replace('s-frozen', 's-live');
            badge.textContent = '정규장';
          }
          const note = panel.querySelector('.s-rec-summary p');
          if (note) note.textContent = '시가 조건 종료 · 장중 가격은 적용하지 않습니다. 시가 판정은 일봉으로 다시 확인합니다.';
        }
        for (const node of waiting()) {
          const row = venue.observations.find(m => m.ticker === node.dataset.openTicker);
          const check = row?.opening_check;
          if (!check) continue;
          node.dataset.status = check.status;
          const title = node.querySelector('strong');
          const detail = node.querySelector('small');
          if (title.textContent !== check.title) title.textContent = check.title;
          if (detail.textContent !== check.detail) detail.textContent = check.detail;
        }
      } catch {
        // Leave the dated record alone on disconnect or session expiry.
      } finally {
        fetching = false;
        schedule();
      }
    }
    function resume() {
      if (!document.hidden && !fetching && next <= now()) {
        window.clearTimeout(timer);
        update();
      }
    }
    document.addEventListener('visibilitychange', resume);
    schedule();
  }
})();
